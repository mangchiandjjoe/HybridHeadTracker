/*
 * XIAO nRF52840 Sense - Wireless (BLE) + Wired (USB) Head Tracker for OpenTrack
 *
 * Board package : Seeed nRF52 Boards (Adafruit nRF52 core, NOT mbed)
 * Board         : Seeed XIAO nRF52840 Sense
 * Required lib  : Seeed Arduino LSM6DS3 (only 1 external library needed!)
 *
 * Hardware:
 *   - Built-in LSM6DS3TR-C 6-axis IMU (I2C addr 0x6A)
 *   - LiPo battery on BAT+/BAT- pads with SPDT power switch in series on (+)
 *     (Switch MUST be ON to charge over USB and to use while charging)
 *   - Recenter tact switch between D0 and GND (INPUT_PULLUP)
 *     * Short press : Recenter (set current orientation as 0, 0, 0)
 *     * Long press  : >= 2s, recalibrate gyro bias (keep headset still!)
 *
 * Output protocol (identical over USB Serial 115200 & BLE Nordic UART Service):
 *   yaw,pitch,roll,vbat_mv,btn\n   (angles in degrees, ~100 Hz)
 *
 * Input commands (from PC over USB Serial or BLE):
 *   'r' : Recenter
 *   'c' : Recalibrate gyro bias
 */

#include <Arduino.h>
#include <Wire.h>
#include <LSM6DS3.h>
#include <bluefruit.h>
#include <math.h>

// ===================== USER CONFIGURATION =====================
#define DEVICE_NAME          "XIAO-HeadTracker"

// Mounting orientation on headset ear-cup adapter:
//   0 = MOUNT_RIGHT (board flat on RIGHT ear cup, USB-C pointing DOWN, chips facing OUT)
//   1 = MOUNT_LEFT  (board flat on LEFT ear cup,  USB-C pointing DOWN, chips facing OUT)
//   2 = MOUNT_TOP   (board flat on headband top,  USB-C pointing BACK)
// If an axis moves opposite/swapped after mounting, adjust remapIMU() below.
#define MOUNT_RIGHT          0
#define MOUNT_LEFT           1
#define MOUNT_TOP            2
#define MOUNT_SIDE           MOUNT_RIGHT

// Recenter button pin (connect tact switch between D0 and GND)
#define PIN_RECENTER_BTN     D0

// Charging current: 0 = 50mA (default, safe for <150mAh), 1 = 100mA (for >=150mAh)
#define ENABLE_100MA_CHARGE  1

// Output rate (Hz)
#define OUTPUT_RATE_HZ       100
#define OUTPUT_INTERVAL_US   (1000000UL / OUTPUT_RATE_HZ)

// Madgwick filter gain (beta): lower = smoother/less accel noise, higher = faster tilt correction
#define MADGWICK_BETA        0.040f

// ZUPT (Zero-Velocity Update) auto gyro bias tracking when head is completely still
#define ZUPT_GYRO_THRESH_RAD 0.025f   // ~1.4 deg/s
#define ZUPT_ACCEL_TOL_G     0.08f    // | |a| - 1g | < 0.08g
#define ZUPT_STILL_DELAY_MS  1200     // must stay still for 1.2s before adapting
#define ZUPT_BIAS_ALPHA      0.003f   // slow, smooth thermal drift tracking

// Gyro bias calibration duration on boot / long press (samples at ~100Hz -> 200 = ~2s)
#define CALIB_SAMPLES        200

// Button timings (ms)
#define BTN_DEBOUNCE_MS      40
#define BTN_LONGPRESS_MS     2000

// Battery voltage reading interval (ms)
#define VBAT_INTERVAL_MS     2000
// ==============================================================

// XIAO nRF52840 internal battery pins (Seeed nRF52 Boards core)
#ifndef PIN_VBAT
  #define PIN_VBAT           (32)   // P0.31 / AIN7 via voltage divider
#endif
#ifndef VBAT_ENABLE
  #define VBAT_ENABLE        (14)   // P0.14 LOW enables divider
#endif
#ifndef PIN_HICHG
  #define PIN_HICHG          (22)   // P0.13 LOW = 100mA, INPUT/HIGH = 50mA
#endif

LSM6DS3 imu(I2C_MODE, 0x6A);
BLEUart bleuart;

// Quaternion state (world -> sensor)
float q0 = 1.0f, q1 = 0.0f, q2 = 0.0f, q3 = 0.0f;

// Reference (recenter) conjugate quaternion so resetting works cleanly at any tilt
float r0 = 1.0f, r1 = 0.0f, r2 = 0.0f, r3 = 0.0f;

// Gyro bias (rad/s) in remapped body frame
float gxBias = 0.0f, gyBias = 0.0f, gzBias = 0.0f;

// ZUPT stillness tracking
unsigned long stillStartMs = 0;
bool isStill = false;

// Timing
unsigned long lastUpdateUs = 0;
unsigned long lastOutputUs = 0;
unsigned long lastVbatMs   = 0;

// Battery voltage (mV)
uint16_t vbatMv = 0;

// Button state
bool lastBtnRaw       = HIGH;
bool btnStable        = HIGH;
bool btnLongTriggered = false;
unsigned long btnChangeMs = 0;
unsigned long btnDownMs   = 0;

// Flash indicator timer
unsigned long flashUntilMs = 0;
bool flashCyan = false;

// ---------------- LED Helpers (active LOW on XIAO nRF52840) ----------------
static inline void setLed(bool r, bool g, bool b) {
  digitalWrite(LED_RED,   r ? LOW : HIGH);
  digitalWrite(LED_GREEN, g ? LOW : HIGH);
  digitalWrite(LED_BLUE,  b ? LOW : HIGH);
}

// ---------------- Axis Remapping (Sensor -> Body Frame) ----------------
// Body frame convention (right-handed):
//   +X = Forward (nose direction)
//   +Y = Left    (left ear direction)
//   +Z = Up      (top of head)
static inline void remapIMU(
  float sax, float say, float saz,
  float sgx, float sgy, float sgz,
  float &ax, float &ay, float &az,
  float &gx, float &gy, float &gz
) {
#if MOUNT_SIDE == MOUNT_RIGHT
  // Mounted vertically on right ear cup, USB-C down, chip side facing out (+right)
  ax = -say;  ay = -saz;  az =  sax;
  gx = -sgy;  gy = -sgz;  gz =  sgx;
#elif MOUNT_SIDE == MOUNT_LEFT
  // Mounted vertically on left ear cup, USB-C down, chip side facing out (+left)
  ax =  say;  ay =  saz;  az =  sax;
  gx =  sgy;  gy =  sgz;  gz =  sgx;
#else
  // MOUNT_TOP: flat on headband top, USB-C toward back of head
  ax =  sax;  ay =  say;  az =  saz;
  gx =  sgx;  gy =  sgy;  gz =  sgz;
#endif
}

// ---------------- Self-contained Madgwick IMU Filter (6-axis) ----------------
static inline float invSqrt(float x) {
  return 1.0f / sqrtf(x);
}

void madgwickUpdateIMU(float gx, float gy, float gz, float ax, float ay, float az, float dt) {
  float recipNorm;
  float s0, s1, s2, s3;
  float qDot1, qDot2, qDot3, qDot4;
  float _2q0, _2q1, _2q2, _2q3, _4q0, _4q1, _4q2, _8q1, _8q2, q0q0, q1q1, q2q2, q3q3;

  // Rate of change of quaternion from gyroscope (rad/s)
  qDot1 = 0.5f * (-q1 * gx - q2 * gy - q3 * gz);
  qDot2 = 0.5f * ( q0 * gx + q2 * gz - q3 * gy);
  qDot3 = 0.5f * ( q0 * gy - q1 * gz + q3 * gx);
  qDot4 = 0.5f * ( q0 * gz + q1 * gy - q2 * gx);

  // Compute feedback only if accelerometer measurement valid
  if (!((ax == 0.0f) && (ay == 0.0f) && (az == 0.0f))) {
    recipNorm = invSqrt(ax * ax + ay * ay + az * az);
    ax *= recipNorm;
    ay *= recipNorm;
    az *= recipNorm;

    _2q0 = 2.0f * q0; _2q1 = 2.0f * q1; _2q2 = 2.0f * q2; _2q3 = 2.0f * q3;
    _4q0 = 4.0f * q0; _4q1 = 4.0f * q1; _4q2 = 4.0f * q2;
    _8q1 = 8.0f * q1; _8q2 = 8.0f * q2;
    q0q0 = q0 * q0; q1q1 = q1 * q1; q2q2 = q2 * q2; q3q3 = q3 * q3;

    // Gradient descent algorithm corrective step
    s0 = _4q0 * q2q2 + _2q2 * ax + _4q0 * q1q1 - _2q1 * ay;
    s1 = _4q1 * q3q3 - _2q3 * ax + 4.0f * q0q0 * q1 - _2q0 * ay - _4q1 + _8q1 * q1q1 + _8q1 * q2q2 + _4q1 * az;
    s2 = 4.0f * q0q0 * q2 + _2q0 * ax + _4q2 * q3q3 - _2q3 * ay - _4q2 + _8q2 * q1q1 + _8q2 * q2q2 + _4q2 * az;
    s3 = 4.0f * q1q1 * q3 - _2q1 * ax + 4.0f * q2q2 * q3 - _2q2 * ay;

    float sNorm = s0 * s0 + s1 * s1 + s2 * s2 + s3 * s3;
    if (sNorm > 0.0f) {
      recipNorm = invSqrt(sNorm);
      s0 *= recipNorm; s1 *= recipNorm; s2 *= recipNorm; s3 *= recipNorm;

      qDot1 -= MADGWICK_BETA * s0;
      qDot2 -= MADGWICK_BETA * s1;
      qDot3 -= MADGWICK_BETA * s2;
      qDot4 -= MADGWICK_BETA * s3;
    }
  }

  // Integrate rate of change of quaternion
  q0 += qDot1 * dt;
  q1 += qDot2 * dt;
  q2 += qDot3 * dt;
  q3 += qDot4 * dt;

  // Normalize quaternion
  recipNorm = invSqrt(q0 * q0 + q1 * q1 + q2 * q2 + q3 * q3);
  q0 *= recipNorm; q1 *= recipNorm; q2 *= recipNorm; q3 *= recipNorm;
}

// ---------------- Quaternion Recenter & Euler Conversion ----------------
// Decompose q into (qYaw * qTilt) so recenter aligns both facing direction AND
// compensates for slight ear-cup mounting tilt without cross-axis coupling.
void recenter() {
  // Store conjugate of current quaternion as full 3D reference
  r0 =  q0;
  r1 = -q1;
  r2 = -q2;
  r3 = -q3;

  flashCyan = true;
  flashUntilMs = millis() + 180;
}

void getRelativeEulerDeg(float &yaw, float &pitch, float &roll) {
  // Compute world-frame relative rotation: qRel = qCurrent * qRefConj
  // Using right-multiplication aligns yaw strictly around world gravity (vertical)
  // so slight mounting tilt on the ear-cup adapter doesn't mix Yaw into Roll/Pitch!
  float w = q0 * r0 - q1 * r1 - q2 * r2 - q3 * r3;
  float x = q0 * r1 + q1 * r0 + q2 * r3 - q3 * r2;
  float y = q0 * r2 - q1 * r3 + q2 * r0 + q3 * r1;
  float z = q0 * r3 + q1 * r2 - q2 * r1 + q3 * r0;

  const float RAD2DEG = 57.2957795f;

  // Roll (X-axis)
  float sinr_cosp = 2.0f * (w * x + y * z);
  float cosr_cosp = 1.0f - 2.0f * (x * x + y * y);
  roll = atan2f(sinr_cosp, cosr_cosp) * RAD2DEG;

  // Pitch (Y-axis)
  float sinp = 2.0f * (w * y - z * x);
  if (fabsf(sinp) >= 1.0f) {
    pitch = copysignf(90.0f, sinp);
  } else {
    pitch = asinf(sinp) * RAD2DEG;
  }

  // Yaw (Z-axis)
  float siny_cosp = 2.0f * (w * z + x * y);
  float cosy_cosp = 1.0f - 2.0f * (y * y + z * z);
  yaw = atan2f(siny_cosp, cosy_cosp) * RAD2DEG;
}

// ---------------- Gyro Bias Calibration ----------------
void calibrateGyro() {
  const float DEG2RAD = 0.0174532925f;
  double sumX = 0.0, sumY = 0.0, sumZ = 0.0;

  for (int i = 0; i < CALIB_SAMPLES; i++) {
    // Rapid red blink during calibration
    setLed((i / 10) % 2 == 0, false, false);

    float ax, ay, az, gx, gy, gz;
    remapIMU(
      imu.readFloatAccelX(), imu.readFloatAccelY(), imu.readFloatAccelZ(),
      imu.readFloatGyroX() * DEG2RAD, imu.readFloatGyroY() * DEG2RAD, imu.readFloatGyroZ() * DEG2RAD,
      ax, ay, az, gx, gy, gz
    );
    sumX += gx;
    sumY += gy;
    sumZ += gz;
    delay(10);
  }

  gxBias = (float)(sumX / CALIB_SAMPLES);
  gyBias = (float)(sumY / CALIB_SAMPLES);
  gzBias = (float)(sumZ / CALIB_SAMPLES);

  // Reset orientation to identity and recenter
  q0 = 1.0f; q1 = 0.0f; q2 = 0.0f; q3 = 0.0f;
  recenter();
  lastUpdateUs = micros();
}

// ---------------- Battery Voltage Reader ----------------
uint16_t readBatteryMv() {
  pinMode(VBAT_ENABLE, OUTPUT);
  digitalWrite(VBAT_ENABLE, LOW);  // Enable divider
  delayMicroseconds(500);

  uint32_t raw = analogRead(PIN_VBAT);

  // Disable divider to save power when on battery
  pinMode(VBAT_ENABLE, INPUT);

  // 12-bit ADC (0..4095), internal ref 3.6V (AR_INTERNAL_3_0 / default 3.6V on nRF52),
  // voltage divider on XIAO nRF52840: R1 = 1M, R2 = 510k -> factor = (1000 + 510) / 510 = 2.9608
  float vPin = (raw / 4095.0f) * 3.6f;
  float vBat = vPin * (1510.0f / 510.0f);
  return (uint16_t)(vBat * 1000.0f);
}

// ---------------- BLE Setup ----------------
void startBLE() {
  Bluefruit.configPrphBandwidth(BANDWIDTH_MAX);
  Bluefruit.begin();
  Bluefruit.setTxPower(4);
  Bluefruit.setName(DEVICE_NAME);
  Bluefruit.autoConnLed(false);

  // Low-latency connection interval (7.5ms - 15ms) for responsive head tracking
  Bluefruit.Periph.setConnInterval(6, 12);

  bleuart.begin();

  Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
  Bluefruit.Advertising.addTxPower();
  Bluefruit.Advertising.addService(bleuart);
  Bluefruit.ScanResponse.addName();

  Bluefruit.Advertising.restartOnDisconnect(true);
  Bluefruit.Advertising.setInterval(32, 244);   // 20ms fast / 152.5ms slow
  Bluefruit.Advertising.setFastTimeout(30);
  Bluefruit.Advertising.start(0);
}

// ---------------- Command Handler (USB & BLE) ----------------
void handleCommand(char c) {
  if (c == 'r' || c == 'R') {
    recenter();
  } else if (c == 'c' || c == 'C') {
    calibrateGyro();
  }
}

void setup() {
  // LEDs
  pinMode(LED_RED, OUTPUT);
  pinMode(LED_GREEN, OUTPUT);
  pinMode(LED_BLUE, OUTPUT);
  setLed(false, false, true);

  // Recenter button
  pinMode(PIN_RECENTER_BTN, INPUT_PULLUP);

  // Battery charge current configuration
#if ENABLE_100MA_CHARGE
  pinMode(PIN_HICHG, OUTPUT);
  digitalWrite(PIN_HICHG, LOW);   // 100mA fast charge
#else
  pinMode(PIN_HICHG, INPUT);      // 50mA default safe charge
#endif

  // ADC setup for battery reading
  analogReadResolution(12);
  analogReference(AR_DEFAULT);

  // USB CDC Serial (do NOT block waiting for Serial so wireless battery mode works!)
  Serial.begin(115200);

  // Init IMU with high-precision settings for head tracking:
  //   - Gyro 500 dps (4x finer resolution & lower noise than default 2000 dps)
  //   - Accel 4 g, ODR 208 Hz for fast, clean Madgwick updates
  Wire.begin();
  Wire.setClock(400000);
  imu.settings.gyroRange        = 500;
  imu.settings.gyroSampleRate   = 208;
  imu.settings.accelRange       = 4;
  imu.settings.accelSampleRate  = 208;
  if (imu.begin() != 0) {
    // Solid red error blink if IMU fails to init
    while (1) {
      setLed(true, false, false);
      delay(250);
      setLed(false, false, false);
      delay(250);
    }
  }

  // Initial gyro bias calibration (keep headset still for ~2s after power on)
  calibrateGyro();

  // Initial battery read
  vbatMv = readBatteryMv();
  lastVbatMs = millis();

  // Start BLE advertising
  startBLE();

  lastUpdateUs = micros();
  lastOutputUs = lastUpdateUs;
}

void loop() {
  const float DEG2RAD = 0.0174532925f;
  unsigned long nowUs = micros();
  unsigned long nowMs = millis();

  // --- 1. Process incoming commands from USB or BLE ---
  while (Serial.available() > 0) {
    handleCommand((char)Serial.read());
  }
  while (bleuart.available() > 0) {
    handleCommand((char)bleuart.read());
  }

  // --- 2. Handle Recenter / Calibration Button ---
  bool rawBtn = digitalRead(PIN_RECENTER_BTN);
  bool btnFlag = false;

  if (rawBtn != lastBtnRaw) {
    lastBtnRaw = rawBtn;
    btnChangeMs = nowMs;
  }
  if ((nowMs - btnChangeMs) >= BTN_DEBOUNCE_MS) {
    if (rawBtn != btnStable) {
      btnStable = rawBtn;
      if (btnStable == LOW) {
        btnDownMs = nowMs;
        btnLongTriggered = false;
      } else {
        // Released before long press -> Recenter!
        if (!btnLongTriggered) {
          recenter();
          btnFlag = true;
        }
      }
    } else if (btnStable == LOW && !btnLongTriggered && (nowMs - btnDownMs) >= BTN_LONGPRESS_MS) {
      btnLongTriggered = true;
      calibrateGyro();
    }
  }

  // --- 3. Read IMU & update Madgwick filter ---
  float dt = (nowUs - lastUpdateUs) * 1e-6f;
  if (dt >= 0.002f) {  // Cap filter loop to ~500Hz max
    if (dt > 0.1f) dt = 0.01f;
    lastUpdateUs = nowUs;

    float ax, ay, az, gx, gy, gz;
    remapIMU(
      imu.readFloatAccelX(), imu.readFloatAccelY(), imu.readFloatAccelZ(),
      imu.readFloatGyroX() * DEG2RAD, imu.readFloatGyroY() * DEG2RAD, imu.readFloatGyroZ() * DEG2RAD,
      ax, ay, az, gx, gy, gz
    );

    float gxc = gx - gxBias;
    float gyc = gy - gyBias;
    float gzc = gz - gzBias;

    // ZUPT (Zero-Velocity Update): adapt gyro bias slowly when head is completely still
    float gyroMag = sqrtf(gxc * gxc + gyc * gyc + gzc * gzc);
    float accelMag = sqrtf(ax * ax + ay * ay + az * az);
    if (gyroMag < ZUPT_GYRO_THRESH_RAD && fabsf(accelMag - 1.0f) < ZUPT_ACCEL_TOL_G) {
      if (!isStill) {
        isStill = true;
        stillStartMs = nowMs;
      } else if ((nowMs - stillStartMs) >= ZUPT_STILL_DELAY_MS) {
        gxBias += ZUPT_BIAS_ALPHA * (gx - gxBias);
        gyBias += ZUPT_BIAS_ALPHA * (gy - gyBias);
        gzBias += ZUPT_BIAS_ALPHA * (gz - gzBias);
      }
    } else {
      isStill = false;
    }

    madgwickUpdateIMU(gx - gxBias, gy - gyBias, gz - gzBias, ax, ay, az, dt);
  }

  // --- 4. Periodic battery reading ---
  if ((nowMs - lastVbatMs) >= VBAT_INTERVAL_MS) {
    lastVbatMs = nowMs;
    vbatMv = readBatteryMv();
  }

  // --- 5. Send attitude over BOTH USB Serial and BLE UART ---
  if ((nowUs - lastOutputUs) >= OUTPUT_INTERVAL_US) {
    lastOutputUs = nowUs;

    float yaw, pitch, roll;
    getRelativeEulerDeg(yaw, pitch, roll);

    char buf[48];
    int len = snprintf(buf, sizeof(buf), "%.2f,%.2f,%.2f,%u,%d\n", yaw, pitch, roll, vbatMv, btnFlag ? 1 : 0);

    if (Serial) {
      Serial.write((const uint8_t *)buf, len);
    }
    if (Bluefruit.connected() && bleuart.notifyEnabled()) {
      bleuart.write((const uint8_t *)buf, len);
    }
  }

  // --- 6. Status LED ---
  if (flashCyan && nowMs < flashUntilMs) {
    setLed(false, true, true);
  } else if (Bluefruit.connected() || (bool)Serial) {
    // Soft green heartbeat when connected
    setLed(false, (nowMs % 1500) < 120, false);
  } else {
    // Blue slow blink while advertising
    setLed(false, false, (nowMs % 1000) < 150);
  }
}
