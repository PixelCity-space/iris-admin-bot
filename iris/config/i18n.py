"""Internationalization, feedback icon mapping, and localized Messages registry."""

import json
import os

from iris.config.logging import log
from iris.config.settings import Config
from iris.ui.icons import Icons

_translations: dict[str, dict[str, str]] = {}
_current_lang = "hu"

# Maps translation keys to either an attribute name on `Icons` or a literal emoji prefix.
_FEEDBACK_ICONS: dict[str, str] = {
    "error_generic": "ERROR",
    "ERR_STATS_LOAD": "ERROR",
    "ERR_GENERIC": "ERROR",
    "RR_ERROR_ROLE_NOT_FOUND": "ERROR",
    "RR_ERROR_GENERIC": "ERROR",
    "no_permission": "WARNING",
    "admin_only": "WARNING",
    "ERR_NO_DATA": "WARNING",
    "ERR_NO_DATA_PERIOD": "WARNING",
    "ERR_ADMIN_ONLY": "WARNING",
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
    "PRESENCE_WATCHING": "🤫",
    "PRESENCE_WATCHING_PLAYERS": "🤫",
    "PRESENCE_LISTENING_VOICE": "🤫",
    "PRESENCE_TRACKING_GAMES": "🤫",
    "PRESENCE_PRAISING_ELITE": "🏆",
    "PRESENCE_TOP_GAME": "🎮",
    "PRESENCE_SASSY_1": "🤫",
    "PRESENCE_SASSY_2": "🤫",
    "PRESENCE_SASSY_3": "🤫",
    "SECTION_VETERAN": "VETERAN",
    "ELITE_SPOTIFY": "SPOTIFY",
    "ELITE_GAMER_TOTAL": "GAMER",
    "ELITE_GAMER_VARIETY": "VARIETY",
    "ELITE_STREAMER": "STREAMER",
    "ELITE_MEMELORD": "MEME",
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
    if ref.isascii() and hasattr(Icons, ref):
        return str(getattr(Icons, ref))
    return ref


def load_locales() -> None:
    """Load all locale JSON files from config/locales."""
    global _translations
    locales_path = Config.LOCALES_DIR

    if not os.path.exists(locales_path):
        log.warning(f"Locales path not found at {locales_path}")
        return

    loaded: dict[str, dict[str, str]] = {}
    for filename in os.listdir(locales_path):
        if filename.endswith(".json"):
            lang_code = filename[:-5]
            try:
                with open(os.path.join(locales_path, filename), "r", encoding="utf-8") as f:
                    loaded[lang_code] = json.load(f)
            except Exception as e:
                log.error(f"Error loading locale {filename}: {e}", exc_info=True)
    _translations = loaded


def get_available_keys() -> set[str]:
    """Return the union of all translation keys across loaded locales."""
    keys: set[str] = set()
    for lang_dict in _translations.values():
        keys.update(lang_dict.keys())
    return keys


def set_language(lang_code: str) -> None:
    global _current_lang
    _current_lang = lang_code.lower()


def t(key: str, **kwargs) -> str:
    """Translate key in the active language and apply kwargs formatting if provided."""
    lang_dict = _translations.get(_current_lang, _translations.get("en", {}))
    text = lang_dict.get(key)

    if text is None:
        text = _translations.get("en", {}).get(key, key)

    if kwargs and isinstance(text, str):
        try:
            text = text.format(**kwargs)
        except (KeyError, ValueError, IndexError) as e:
            log.warning(f"Failed to format translation key '{key}' with {list(kwargs.keys())}: {e}")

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


class Messages:
    """Dynamic localization container populated from locale JSON files."""

    @classmethod
    def load_language(cls, lang_code: str) -> None:
        load_locales()
        set_language(lang_code)
        for key in get_available_keys():
            setattr(cls, key, get_feedback(key))

    @classmethod
    def get_lb_title(cls, timeframe: str) -> str:
        return {
            "weekly": cls.LB_TITLE_WEEKLY,
            "monthly": cls.LB_TITLE_MONTHLY,
            "alltime": cls.LB_TITLE_ALLTIME,
        }.get(timeframe.lower(), cls.LB_TITLE_DEFAULT)


Messages.load_language(Config.LANGUAGE)
