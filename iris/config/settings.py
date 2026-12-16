"""Centralized configuration loader for environment variables and domain JSON configs."""

import os
from collections.abc import Callable
from typing import Any

from dotenv import load_dotenv

from iris.config.logging import configure_log_level, log
from iris.config.store import read_config_json, require_key, require_type
from iris.config.validation import validate_config, validate_domain_config
from iris.utils.formatting import parse_color

load_dotenv(override=True)
configure_log_level(os.getenv("LOG_LEVEL", "INFO"))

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

        roles = require_key(bot_cfg, "roles", dict, "config/bot.json")
        cls.STAGE_1_ROLE_ID = require_key(roles, "stage_1_id", int, "config/bot.json:roles")
        cls.STAGE_2_ROLE_ID = require_key(roles, "stage_2_id", int, "config/bot.json:roles")
        cls.BASIC_MEMBER_ROLE_ID = require_key(roles, "basic_member_role_id", int, "config/bot.json:roles")
        cls.BASIC_MEMBER_EXCLUDED_ROLES = frozenset(
            require_key(roles, "basic_member_excluded_roles", list, "config/bot.json:roles")
        )
        cls.ELITE_EXCLUDE_ROLE_ID = require_key(roles, "elite_exclude_role_id", int, "config/bot.json:roles")
        raw_role_sync = roles.get("role_sync")
        cls.ROLE_SYNC = (
            require_type(raw_role_sync, dict, "config/bot.json:roles.role_sync")
            if raw_role_sync is not None
            else {}
        )

        channels = require_key(bot_cfg, "channels", dict, "config/bot.json")
        cls.GUILD_ID = require_key(channels, "guild_id", int, "config/bot.json:channels")
        cls.AFK_CHANNEL_ID = require_key(channels, "afk_id", int, "config/bot.json:channels")
        cls.EXCLUDED_CHANNELS = frozenset(
            require_key(channels, "excluded", list, "config/bot.json:channels")
        )

        ui = require_key(bot_cfg, "ui", dict, "config/bot.json")
        cls.PREFIX = require_key(ui, "prefix", str, "config/bot.json:ui")
        cls.SUFFIX = require_key(ui, "suffix", str, "config/bot.json:ui")
        cls.LEADERBOARD_LIMIT = require_key(ui, "leaderboard_limit", int, "config/bot.json:ui")
        cls.REPORT_LOG_LIMIT = require_key(ui, "report_log_limit", int, "config/bot.json:ui")
        cls.DEFAULT_GAMES = require_key(ui, "default_games", dict, "config/bot.json:ui")
        cls.LANGUAGE = require_key(ui, "language", str, "config/bot.json:ui")
        cls.GAME_ROLE_PREFIX = require_key(ui, "game_role_prefix", str, "config/bot.json:ui")
        cls.PRESENCE_ROTATION_MINUTES = require_key(
            ui, "presence_rotation_minutes", (int, float), "config/bot.json:ui"
        )
        cls.PRESENCE_ROTATION = require_key(ui, "presence_rotation", list, "config/bot.json:ui")
        cls.COLOR_PRIMARY = parse_color(
            require_key(ui, "color_primary", (int, str), "config/bot.json:ui"), strict=True
        )
        cls.COLOR_SUCCESS = parse_color(
            require_key(ui, "color_success", (int, str), "config/bot.json:ui"), strict=True
        )
        cls.COLOR_WARNING = parse_color(
            require_key(ui, "color_warning", (int, str), "config/bot.json:ui"), strict=True
        )
        cls.COLOR_DANGER = parse_color(
            require_key(ui, "color_danger", (int, str), "config/bot.json:ui"), strict=True
        )
        cls.COLOR_ACCENT = parse_color(
            require_key(ui, "color_accent", (int, str), "config/bot.json:ui"), strict=True
        )
        cls.DEFAULT_STREAM_NAME = require_key(ui, "default_stream_name", str, "config/bot.json:ui")

        media = require_key(bot_cfg, "media", dict, "config/bot.json")
        cls.MEDIA_PATTERNS = require_key(media, "patterns", list, "config/bot.json:media")

        user_mapping = require_key(bot_cfg, "user_mapping", dict, "config/bot.json")
        parsed_mapping: dict[int, int] = {}
        for raw_alt, raw_main in user_mapping.items():
            if not isinstance(raw_alt, str) or not raw_alt.strip().isdigit():
                raise ValueError(f"config/bot.json:user_mapping keys must be numeric snowflake strings, got {raw_alt!r}")
            alt_id = int(raw_alt.strip())
            main_id = require_type(raw_main, int, f"config/bot.json:user_mapping[{raw_alt!r}]")
            if alt_id <= 0 or main_id <= 0:
                raise ValueError(
                    f"config/bot.json:user_mapping IDs must be positive integers, got {alt_id!r} -> {main_id!r}"
                )
            parsed_mapping[alt_id] = main_id
        cls.USER_MAPPING = parsed_mapping
        cls._rebuild_main_to_alts()

        thresholds = require_key(activity_data, "thresholds", dict, "config/activity.json")
        cls.STAGE_1_DAYS = require_key(thresholds, "stage_1_days", int, "config/activity.json:thresholds")
        cls.STAGE_2_GRACE_DAYS = require_key(thresholds, "stage_2_grace_days", int, "config/activity.json:thresholds")
        cls.INACTIVE_GAME_DAYS = require_key(thresholds, "inactive_game_days", int, "config/activity.json:thresholds")
        cls.SOCIAL_STATS_DAYS = require_key(thresholds, "social_stats_days", int, "config/activity.json:thresholds")
        cls.CHECK_INTERVAL_HOURS = require_key(
            thresholds, "check_interval_hours", (int, float), "config/activity.json:thresholds"
        )
        cls.ELITE_WIN_THRESHOLD = require_key(thresholds, "elites_win_threshold", int, "config/activity.json:thresholds")
        cls.VARIETY_MIN_MINUTES = require_key(
            thresholds, "variety_min_minutes", (int, float), "config/activity.json:thresholds"
        )
        cls.BASIC_MEMBER_THRESHOLD_MINS = require_key(
            thresholds, "basic_member_time_threshold_minutes", (int, float), "config/activity.json:thresholds"
        )

        scoring = require_key(activity_data, "scoring", dict, "config/activity.json")
        cls.POINTS_MESSAGE_BASE = require_key(scoring, "points_message_base", (int, float), "config/activity.json:scoring")
        cls.POINTS_MESSAGE_SCALE = require_key(scoring, "points_message_scale", (int, float), "config/activity.json:scoring")
        cls.POINTS_MESSAGE_MAX = require_key(scoring, "points_message_max", (int, float), "config/activity.json:scoring")
        cls.MESSAGE_DUPLICATE_WINDOW_SECONDS = require_key(
            scoring, "message_duplicate_window_seconds", (int, float), "config/activity.json:scoring"
        )
        cls.POINTS_REACTION = require_key(scoring, "points_reaction", (int, float), "config/activity.json:scoring")
        cls.REACTION_COOLDOWN_SECONDS = require_key(
            scoring, "reaction_cooldown_seconds", (int, float), "config/activity.json:scoring"
        )
        cls.POINTS_VOICE = require_key(scoring, "points_voice_per_min", (int, float), "config/activity.json:scoring")
        cls.POINTS_STREAM_BONUS = require_key(
            scoring, "points_voice_streaming_bonus", (int, float), "config/activity.json:scoring"
        )
        cls.POINTS_VIDEO_BONUS = require_key(scoring, "points_voice_video_bonus", (int, float), "config/activity.json:scoring")
        cls.POINTS_MEDIA_BONUS = require_key(scoring, "points_media_bonus", (int, float), "config/activity.json:scoring")

        cls.ELITE_ROLES = elites_data

        notif_defaults = require_key(notif_data, "notification_defaults", dict, "config/notifications.json")
        cls.WELCOME = {
            **notif_defaults,
            **require_key(notif_data, "welcome", dict, "config/notifications.json"),
        }
        cls.LEAVE = {
            **notif_defaults,
            **require_key(notif_data, "leave", dict, "config/notifications.json"),
        }
        cls.BOOST = {
            **notif_defaults,
            **require_key(notif_data, "boost", dict, "config/notifications.json"),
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
            val_error = cls.validate_domain()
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
    def validate_domain(cls) -> str | None:
        return validate_domain_config(cls)

    @classmethod
    def validate(cls) -> str | None:
        return validate_config(cls)


Config.initialize()
