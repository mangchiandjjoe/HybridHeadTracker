@echo off
cd /d %~dp0
pip install -r requirements.txt
pyinstaller --noconfirm --onefile --windowed --collect-all mediapipe --hidden-import pygame --add-data "models\face_landmarker.task;models" --add-data "freetrack;freetrack" --add-data "locales;locales" --name HybridHeadTracker app.py
echo.
echo Build complete: dist\HybridHeadTracker.exe
pause
