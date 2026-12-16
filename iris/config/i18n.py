"""Internationalization, feedback icon mapping, and localized Messages registry."""

import json
import os
from typing import TYPE_CHECKING, Any

from iris.config.logging import log
from iris.config.settings import Config
from iris.ui.icons import Icons

_translations: dict[str, dict[str, str]] = {}
_current_lang = "hu"

# Maps translation keys to either an attribute name on `Icons` or a literal emoji prefix.
_FEEDBACK_ICONS: dict[str, str] = {
    "ERR_STATS_LOAD": "ERROR",
    "ERR_GENERIC": "ERROR",
    "RR_ERROR_ROLE_NOT_FOUND": "ERROR",
    "RR_ERROR_GENERIC": "ERROR",
    "ERR_NO_DATA": "WARNING",
    "ERR_NO_DATA_PERIOD": "WARNING",
    "LB_EMPTY": "WARNING",
    "ERR_COOLDOWN": "COOLDOWN",
    "CMD_CLEAR_DONE": "SUCCESS",
    "RR_ROLE_ADDED": "SUCCESS",
    "RR_ROLE_REMOVED": "SUCCESS",
    "LB_TITLE_WEEKLY": "CHART",
    "LB_TITLE_MONTHLY": "CHART",
    "LB_TITLE_ALLTIME": "CHART",
    "SECTION_ACTIVITY": "CHART",
    "SECTION_ACTIVITY_7D": "CHART",
    "SECTION_STATS": "STATS",
    "SECTION_COMMUNITY": "COMMUNITY",
    "SECTION_GAMES": "CONTROLLER",
    "SECTION_VETERAN": "VETERAN",
    "WEEKLY_YOUR_PROGRESS": "STATS",
    "MEDAL_1": "MEDAL_1",
    "MEDAL_2": "MEDAL_2",
    "MEDAL_3": "MEDAL_3",
    "EXPORT_TITLE": "📦",
    "STAT_SPOTIFY": "SPOTIFY",
}


def _resolve_feedback_icon(key: str) -> str:
    ref = _FEEDBACK_ICONS.get(key)
    if not ref:
        return ""
    if ref.isascii():
        if not hasattr(Icons, ref):
            raise KeyError(f"Unknown Icons attribute {ref!r} referenced by feedback key {key!r}")
        return str(getattr(Icons, ref))
    return ref


def load_locales() -> None:
    """Load all locale JSON files from config/locales."""
    global _translations
    locales_path = Config.LOCALES_DIR

    if not os.path.exists(locales_path):
        raise FileNotFoundError(f"Locales directory not found at {locales_path}")

    loaded: dict[str, dict[str, str]] = {}
    for filename in sorted(os.listdir(locales_path)):
        if filename.endswith(".json"):
            lang_code = filename[:-5].lower()
            path = os.path.join(locales_path, filename)
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                log.error(f"Error loading locale {path}: {e}", exc_info=True)
                raise
            if not isinstance(data, dict):
                raise TypeError(f"Locale file {path} must contain a JSON object, got {type(data).__name__}")
            bad_vals = [k for k, v in data.items() if not isinstance(k, str) or not isinstance(v, str)]
            if bad_vals:
                raise TypeError(f"Locale file {path} contains non-string entries for keys: {bad_vals[:5]}")
            loaded[lang_code] = data
    if not loaded:
        raise RuntimeError(f"No locale JSON files found in {locales_path}")

    if len(loaded) > 1:
        all_keys: set[str] = set().union(*loaded.values())
        for lang_code, lang_dict in loaded.items():
            missing = sorted(all_keys - lang_dict.keys())
            if missing:
                raise ValueError(
                    f"Locale '{lang_code}' is missing {len(missing)} translation key(s): {missing[:10]}"
                )
    _translations = loaded


def get_available_keys() -> set[str]:
    """Return the union of all translation keys across loaded locales."""
    keys: set[str] = set()
    for lang_dict in _translations.values():
        keys.update(lang_dict.keys())
    return keys


def set_language(lang_code: str) -> None:
    global _current_lang
    if not _translations:
        load_locales()
    normalized = lang_code.lower()
    if normalized not in _translations:
        raise ValueError(
            f"Language '{lang_code}' not found in loaded locales ({sorted(_translations.keys())})"
        )
    _current_lang = normalized


def t(key: str, **kwargs) -> str:
    """Translate key in the active language and apply kwargs formatting if provided."""
    if _current_lang not in _translations:
        raise LookupError(f"Active language '{_current_lang}' is not loaded in translations")
    lang_dict = _translations[_current_lang]
    if key not in lang_dict:
        raise KeyError(f"Missing translation key '{key}' in locale '{_current_lang}'")
    text = lang_dict[key]

    if kwargs:
        try:
            text = text.format(**kwargs)
        except (KeyError, ValueError, IndexError) as e:
            log.error(f"Failed to format translation key '{key}' with {list(kwargs.keys())}: {e}")
            raise

    return text


def get_feedback(key: str, **kwargs) -> str:
    """Resolve localized text for key and prepend its mapped feedback icon if any."""
    emoji_str = _resolve_feedback_icon(key)
    text = t(key, **kwargs)

    if emoji_str and emoji_str in text:
        return text
    if not text:
        return emoji_str.strip()
    return f"{emoji_str} {text}".strip()


class _MessagesMeta(type):
    if TYPE_CHECKING:

        def __getattr__(cls, name: str) -> str: ...


class Messages(metaclass=_MessagesMeta):
    """Dynamic localization container populated from locale JSON files."""

    @classmethod
    def load_language(cls, lang_code: str) -> None:
        load_locales()
        normalized = lang_code.lower()
        if normalized not in _translations:
            raise ValueError(
                f"Configured language '{lang_code}' not found in locales ({sorted(_translations.keys())})"
            )
        set_language(lang_code)
        for key in get_available_keys():
            setattr(cls, key, get_feedback(key))

    @classmethod
    def get_lb_title(cls, timeframe: str) -> str:
        titles = {
            "weekly": cls.LB_TITLE_WEEKLY,
            "monthly": cls.LB_TITLE_MONTHLY,
            "alltime": cls.LB_TITLE_ALLTIME,
        }
        key = timeframe.lower()
        if key not in titles:
            raise ValueError(f"Unsupported leaderboard timeframe: {timeframe!r}")
        return titles[key]


def _sync_runtime_on_reload(config_cls: Any) -> None:
    Icons.setup(config_cls)
    Messages.load_language(config_cls.LANGUAGE)


Messages.load_language(Config.LANGUAGE)
Config.register_reload_hook(_sync_runtime_on_reload)
