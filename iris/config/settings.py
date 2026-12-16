"""Centralized configuration loader for environment variables and domain JSON configs."""

import os
from collections.abc import Callable
from typing import Any

from dotenv import load_dotenv

from iris.config.logging import configure_log_level, log
from iris.config.store import read_config_json, require_type
from iris.config.validation import validate_config
from iris.utils.formatting import parse_color

load_dotenv(override=True)
configure_log_level(os.getenv("LOG_LEVEL", "INFO"))

_DEFAULT_MEDIA_PATTERNS = [
    r"https?://(?:www\.)?(?:youtube\.com|youtu\.be|tiktok\.com|imgur\.com|instagram\.com|giphy\.com|media\.giphy\.com|tenor\.com|fb\.watch|facebook\.com|fbcdn\.net)/[^\s]+",
    r"https?://[^\s]+\.(?:jpg|jpeg|png|gif|webp|mp4|webm|mov)(?:\?[^\s]+)?",
]

ELITE_CATEGORY_CONFIG_MAP = {
    "spotify": "spotify",
    "gamer_total": "godgamer",
    "gamer_variety": "variety",
    "streamer": "streamer",
    "media": "media",
}


class Config:
    PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ROOT_DIR = os.path.dirname(PACKAGE_DIR)
    CONFIG_DIR = os.getenv("IRIS_CONFIG_DIR") or os.path.join(ROOT_DIR, "config")
    LOCALES_DIR = os.path.join(ROOT_DIR, "config", "locales")
    ASSETS_DIR = os.path.join(ROOT_DIR, "assets")
    FONTS_DIR = os.path.join(ASSETS_DIR, "fonts")
    LOGS_DIR = os.path.join(ROOT_DIR, "logs")

    TOKEN = os.getenv("DISCORD_TOKEN")
    DATABASE_URL = os.getenv("DATABASE_URL")
    _reload_hooks: list[Callable[[Any], None]] = []

    STAGE_1_ROLE_ID: int
    STAGE_2_ROLE_ID: int
    BASIC_MEMBER_ROLE_ID: int
    BASIC_MEMBER_EXCLUDED_ROLES: frozenset[int]
    ELITE_EXCLUDE_ROLE_ID: int
    ROLE_SYNC: dict[str, Any]

    GUILD_ID: int
    AFK_CHANNEL_ID: int
    EXCLUDED_CHANNELS: frozenset[int]

    PREFIX: str
    SUFFIX: str
    LEADERBOARD_LIMIT: int
    REPORT_LOG_LIMIT: int
    DEFAULT_GAMES: dict[str, str]
    LANGUAGE: str
    GAME_ROLE_PREFIX: str
    PRESENCE_ROTATION_MINUTES: int
    PRESENCE_ROTATION: list[str]
    COLOR_PRIMARY: int
    COLOR_SUCCESS: int
    COLOR_WARNING: int
    COLOR_DANGER: int
    COLOR_ACCENT: int
    DEFAULT_STREAM_NAME: str

    MEDIA_PATTERNS: list[str]
    USER_MAPPING: dict[int, int]
    MAIN_TO_ALTS: dict[int, tuple[int, ...]]
    _main_to_alts_src: dict[int, int]

    STAGE_1_DAYS: int
    STAGE_2_GRACE_DAYS: int
    INACTIVE_GAME_DAYS: int
    SOCIAL_STATS_DAYS: int
    CHECK_INTERVAL_HOURS: float
    ELITE_WIN_THRESHOLD: int
    VARIETY_MIN_MINUTES: float
    BASIC_MEMBER_THRESHOLD_MINS: float

    POINTS_MESSAGE_BASE: float
    POINTS_MESSAGE_SCALE: float
    POINTS_MESSAGE_MAX: float
    MESSAGE_DUPLICATE_WINDOW_SECONDS: int
    POINTS_REACTION: float
    REACTION_COOLDOWN_SECONDS: int
    POINTS_VOICE: float
    POINTS_STREAM_BONUS: float
    POINTS_VIDEO_BONUS: float
    POINTS_MEDIA_BONUS: float

    ELITE_ROLES: dict[str, Any]
    WELCOME: dict[str, Any]
    LEAVE: dict[str, Any]
    BOOST: dict[str, Any]
    REACTION_ROLES: list[dict[str, Any]]
    LOGGING: dict[str, Any]
    EMOJIS: dict[str, Any]

    @classmethod
    def _load_all(cls) -> None:
        bot_cfg = require_type(read_config_json(cls.CONFIG_DIR, "bot.json"), dict, "config/bot.json")
        activity_data = require_type(read_config_json(cls.CONFIG_DIR, "activity.json"), dict, "config/activity.json")
        elites_data = require_type(read_config_json(cls.CONFIG_DIR, "elites.json"), dict, "config/elites.json")
        notif_data = require_type(read_config_json(cls.CONFIG_DIR, "notifications.json"), dict, "config/notifications.json")
        reaction_roles_data = require_type(
            read_config_json(cls.CONFIG_DIR, "reaction_roles.json"), list, "config/reaction_roles.json"
        )
        logging_data = require_type(read_config_json(cls.CONFIG_DIR, "logging.json"), dict, "config/logging.json")
        emojis_data = require_type(read_config_json(cls.CONFIG_DIR, "emojis.json"), dict, "config/emojis.json")

        roles = require_type(bot_cfg.get("roles", {}), dict, "config/bot.json:roles")
        cls.STAGE_1_ROLE_ID = roles.get("stage_1_id", 0)
        cls.STAGE_2_ROLE_ID = roles.get("stage_2_id", 0)
        cls.BASIC_MEMBER_ROLE_ID = roles.get("basic_member_role_id", 0)
        cls.BASIC_MEMBER_EXCLUDED_ROLES = frozenset(roles.get("basic_member_excluded_roles", []))
        cls.ELITE_EXCLUDE_ROLE_ID = roles.get("elite_exclude_role_id", 0)
        raw_role_sync = roles.get("role_sync")
        cls.ROLE_SYNC = (
            require_type(raw_role_sync, dict, "config/bot.json:roles.role_sync")
            if raw_role_sync is not None
            else {}
        )

        channels = require_type(bot_cfg.get("channels", {}), dict, "config/bot.json:channels")
        cls.GUILD_ID = channels.get("guild_id", 0)
        cls.AFK_CHANNEL_ID = channels.get("afk_id", 0)
        cls.EXCLUDED_CHANNELS = frozenset(channels.get("excluded", []))

        ui = require_type(bot_cfg.get("ui", {}), dict, "config/bot.json:ui")
        cls.PREFIX = ui.get("prefix", "!")
        cls.SUFFIX = ui.get("suffix", "")
        cls.LEADERBOARD_LIMIT = ui.get("leaderboard_limit", 10)
        cls.REPORT_LOG_LIMIT = ui.get("report_log_limit", 300)
        cls.DEFAULT_GAMES = require_type(ui.get("default_games", {}), dict, "config/bot.json:ui.default_games")
        cls.LANGUAGE = ui.get("language", "hu")
        cls.GAME_ROLE_PREFIX = ui.get("game_role_prefix", "Player: ")
        cls.PRESENCE_ROTATION_MINUTES = ui.get("presence_rotation_minutes", 5)
        cls.PRESENCE_ROTATION = require_type(
            ui.get("presence_rotation", ["stats", "sassy"]), list, "config/bot.json:ui.presence_rotation"
        )
        cls.COLOR_PRIMARY = parse_color(ui.get("color_primary"), 0x3498DB, strict=True)
        cls.COLOR_SUCCESS = parse_color(ui.get("color_success"), 0x2ECC71, strict=True)
        cls.COLOR_WARNING = parse_color(ui.get("color_warning"), 0xFEE75C, strict=True)
        cls.COLOR_DANGER = parse_color(ui.get("color_danger"), 0xED4245, strict=True)
        cls.COLOR_ACCENT = parse_color(ui.get("color_accent"), 0xEB459E, strict=True)
        cls.DEFAULT_STREAM_NAME = ui.get("default_stream_name", "Screen")

        media = require_type(bot_cfg.get("media", {}), dict, "config/bot.json:media")
        cls.MEDIA_PATTERNS = require_type(
            media.get("patterns", list(_DEFAULT_MEDIA_PATTERNS)), list, "config/bot.json:media.patterns"
        )

        user_mapping = require_type(bot_cfg.get("user_mapping", {}), dict, "config/bot.json:user_mapping")
        cls.USER_MAPPING = {int(k): int(v) for k, v in user_mapping.items()}
        cls._rebuild_main_to_alts()

        thresholds = require_type(activity_data.get("thresholds", {}), dict, "config/activity.json:thresholds")
        cls.STAGE_1_DAYS = thresholds.get("stage_1_days", 14)
        cls.STAGE_2_GRACE_DAYS = thresholds.get("stage_2_grace_days", 7)
        cls.INACTIVE_GAME_DAYS = thresholds.get("inactive_game_days", 30)
        cls.SOCIAL_STATS_DAYS = thresholds.get("social_stats_days", 30)
        cls.CHECK_INTERVAL_HOURS = thresholds.get("check_interval_hours", 12)
        cls.ELITE_WIN_THRESHOLD = thresholds.get("elites_win_threshold", 5)
        cls.VARIETY_MIN_MINUTES = thresholds.get("variety_min_minutes", 30)
        cls.BASIC_MEMBER_THRESHOLD_MINS = thresholds.get("basic_member_time_threshold_minutes", 15)

        scoring = require_type(activity_data.get("scoring", {}), dict, "config/activity.json:scoring")
        cls.POINTS_MESSAGE_BASE = scoring.get("points_message_base", 1)
        cls.POINTS_MESSAGE_SCALE = scoring.get("points_message_scale", 50)
        cls.POINTS_MESSAGE_MAX = scoring.get("points_message_max", 5)
        cls.MESSAGE_DUPLICATE_WINDOW_SECONDS = scoring.get("message_duplicate_window_seconds", 300)
        cls.POINTS_REACTION = scoring.get("points_reaction", 2)
        cls.REACTION_COOLDOWN_SECONDS = scoring.get("reaction_cooldown_seconds", 15)
        cls.POINTS_VOICE = scoring.get("points_voice_per_min", 2)
        cls.POINTS_STREAM_BONUS = scoring.get("points_voice_streaming_bonus", 2)
        cls.POINTS_VIDEO_BONUS = scoring.get("points_voice_video_bonus", 1)
        cls.POINTS_MEDIA_BONUS = scoring.get("points_media_bonus", 3)

        cls.ELITE_ROLES = elites_data

        notif_defaults = require_type(
            notif_data.get("notification_defaults", {}), dict, "config/notifications.json:notification_defaults"
        )
        cls.WELCOME = {
            **notif_defaults,
            **require_type(notif_data.get("welcome", {}), dict, "config/notifications.json:welcome"),
        }
        cls.LEAVE = {
            **notif_defaults,
            **require_type(notif_data.get("leave", {}), dict, "config/notifications.json:leave"),
        }
        cls.BOOST = {
            **notif_defaults,
            **require_type(notif_data.get("boost", {}), dict, "config/notifications.json:boost"),
        }

        cls.REACTION_ROLES = reaction_roles_data
        cls.LOGGING = logging_data
        cls.EMOJIS = emojis_data

    @classmethod
    def initialize(cls) -> None:
        cls._load_all()

    @classmethod
    def _snapshot_domain_attrs(cls) -> dict[str, Any]:
        keys = (
            "STAGE_1_ROLE_ID", "STAGE_2_ROLE_ID", "BASIC_MEMBER_ROLE_ID",
            "BASIC_MEMBER_EXCLUDED_ROLES", "ELITE_EXCLUDE_ROLE_ID", "ROLE_SYNC",
            "GUILD_ID", "AFK_CHANNEL_ID", "EXCLUDED_CHANNELS",
            "PREFIX", "SUFFIX", "LEADERBOARD_LIMIT", "REPORT_LOG_LIMIT",
            "DEFAULT_GAMES", "LANGUAGE", "GAME_ROLE_PREFIX",
            "PRESENCE_ROTATION_MINUTES", "PRESENCE_ROTATION",
            "COLOR_PRIMARY", "COLOR_SUCCESS", "COLOR_WARNING", "COLOR_DANGER", "COLOR_ACCENT",
            "DEFAULT_STREAM_NAME", "MEDIA_PATTERNS", "USER_MAPPING", "MAIN_TO_ALTS",
            "_main_to_alts_src", "STAGE_1_DAYS", "STAGE_2_GRACE_DAYS",
            "INACTIVE_GAME_DAYS", "SOCIAL_STATS_DAYS", "CHECK_INTERVAL_HOURS",
            "ELITE_WIN_THRESHOLD", "VARIETY_MIN_MINUTES", "BASIC_MEMBER_THRESHOLD_MINS",
            "POINTS_MESSAGE_BASE", "POINTS_MESSAGE_SCALE", "POINTS_MESSAGE_MAX",
            "MESSAGE_DUPLICATE_WINDOW_SECONDS", "POINTS_REACTION", "REACTION_COOLDOWN_SECONDS",
            "POINTS_VOICE", "POINTS_STREAM_BONUS", "POINTS_VIDEO_BONUS", "POINTS_MEDIA_BONUS",
            "ELITE_ROLES", "WELCOME", "LEAVE", "BOOST", "REACTION_ROLES", "LOGGING", "EMOJIS",
        )
        return {k: getattr(cls, k) for k in keys if hasattr(cls, k)}

    @classmethod
    def register_reload_hook(cls, hook: Callable[[Any], None]) -> None:
        """Register a callback invoked with Config after reload or rollback."""
        if hook not in cls._reload_hooks:
            cls._reload_hooks.append(hook)

    @classmethod
    def reload(cls) -> bool:
        """Atomically reload and validate all domain settings from config/*.json."""
        snapshot = cls._snapshot_domain_attrs()
        try:
            cls._load_all()
            if cls.TOKEN and cls.DATABASE_URL:
                val_error = cls.validate()
                if val_error:
                    raise ValueError(f"Config validation failed during reload: {val_error}")
            for hook in cls._reload_hooks:
                hook(cls)
            return True
        except Exception as e:
            for k, v in snapshot.items():
                setattr(cls, k, v)
            for hook in cls._reload_hooks:
                hook(cls)
            log.error(f"Error reloading configs (rolled back to previous state): {e}", exc_info=True)
            raise

    @classmethod
    def _rebuild_main_to_alts(cls) -> None:
        grouped: dict[int, list[int]] = {}
        for alt_id, main_id in cls.USER_MAPPING.items():
            if alt_id != main_id:
                grouped.setdefault(main_id, []).append(alt_id)
        cls.MAIN_TO_ALTS = {
            mid: tuple(alts) for mid, alts in grouped.items()
        }
        cls._main_to_alts_src = dict(cls.USER_MAPPING)

    @classmethod
    def get_main_id(cls, user_id: int) -> int:
        """Resolve an alt account ID to its main user ID (or return user_id)."""
        return cls.USER_MAPPING.get(user_id, user_id)

    @classmethod
    def get_linked_user_ids(cls, user_id: int) -> tuple[int, ...]:
        """Return (main_id, *alt_ids) in O(1) using the pre-indexed reverse map."""
        if not cls.USER_MAPPING:
            return (user_id,)
        if getattr(cls, "_main_to_alts_src", None) != cls.USER_MAPPING:
            cls._rebuild_main_to_alts()
        main_id = cls.get_main_id(user_id)
        alts = cls.MAIN_TO_ALTS.get(main_id, ())
        return (main_id, *alts)

    @classmethod
    def validate(cls) -> str | None:
        return validate_config(cls)


Config.initialize()
