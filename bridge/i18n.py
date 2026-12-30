"""Dynamic JSON-based i18n loader for HybridHeadTracker (default: English).

Drop any `<lang_code>.json` file into `locales/` (either inside the source tree
or right next to `HybridHeadTracker.exe`) to add a new language with no code changes.
"""

import json
import sys
from pathlib import Path
from typing import Dict, List, Tuple

DEFAULT_LANG = "en"
_current_lang = DEFAULT_LANG

LANGUAGES: List[Tuple[str, str]] = []
TRANSLATIONS: Dict[str, Dict[str, str]] = {}


def _locale_search_dirs() -> List[Path]:
    dirs: List[Path] = []
    # 1. Bundled locales inside PyInstaller --onefile archive
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        dirs.append(Path(sys._MEIPASS) / "locales")
    # 2. Source directory locales/
    dirs.append(Path(__file__).resolve().parent / "locales")
    # 3. External locales/ folder next to the executable (overrides / extends built-in)
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent / "locales")
    return dirs


def reload_locales() -> None:
    """Scan all locale directories and load *.json translation resource files."""
    global LANGUAGES, TRANSLATIONS

    loaded: Dict[str, Dict[str, str]] = {}
    names: Dict[str, str] = {}

    for directory in _locale_search_dirs():
        if not directory.exists() or not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    continue
                meta = raw.get("_meta", {})
                code = str(meta.get("code") or path.stem).strip()
                name = str(meta.get("name") or code).strip()
                strings = {k: str(v) for k, v in raw.items() if k != "_meta"}
                if code in loaded:
                    # External file overrides individual keys cleanly
                    loaded[code].update(strings)
                else:
                    loaded[code] = strings
                names[code] = name
            except (OSError, json.JSONDecodeError, TypeError):
                continue

    if DEFAULT_LANG not in loaded:
        loaded[DEFAULT_LANG] = {}
        names[DEFAULT_LANG] = "English"

    TRANSLATIONS = loaded

    # Keep English first, then common order followed by any user-added languages alphabetically
    preferred = ["en", "ko", "ja", "zh", "fr", "de"]
    ordered_codes = [c for c in preferred if c in loaded]
    extra_codes = sorted(c for c in loaded if c not in preferred)
    LANGUAGES = [(c, names.get(c, c)) for c in (ordered_codes + extra_codes)]


def set_language(lang_code: str) -> None:
    global _current_lang
    if not TRANSLATIONS:
        reload_locales()
    _current_lang = lang_code if lang_code in TRANSLATIONS else DEFAULT_LANG


def get_language() -> str:
    return _current_lang


def tr(key: str, **kwargs) -> str:
    if not TRANSLATIONS:
        reload_locales()
    table = TRANSLATIONS.get(_current_lang, TRANSLATIONS.get(DEFAULT_LANG, {}))
    text = table.get(key) or TRANSLATIONS.get(DEFAULT_LANG, {}).get(key, key)
    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text


# Load locale files automatically on import
reload_locales()
