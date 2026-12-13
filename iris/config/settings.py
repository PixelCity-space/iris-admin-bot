"""Centralized configuration loader for environment variables and config/config.json."""

import json
import os
from dotenv import load_dotenv

from iris.config.logging import log
from iris.utils.formatting import parse_color

load_dotenv(override=True)

_DEFAULT_MEDIA_PATTERNS = [
    r"https?://(?:www\.)?(?:youtube\.com|youtu\.be|tiktok\.com|imgur\.com|instagram\.com|giphy\.com|media\.giphy\.com|tenor\.com|fb\.watch|facebook\.com|fbcdn\.net)/[^\s]+",
    r"https?://[^\s]+\.(?:jpg|jpeg|png|gif|webp|mp4|webm|mov)(?:\?[^\s]+)?",
]


class Config:
    PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ROOT_DIR = os.path.dirname(PACKAGE_DIR)
    CONFIG_DIR = os.path.join(ROOT_DIR, "config")
    CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
    LOCALES_DIR = os.path.join(CONFIG_DIR, "locales")
    ASSETS_DIR = os.path.join(ROOT_DIR, "assets")
    FONTS_DIR = os.path.join(ASSETS_DIR, "fonts")
    LOGS_DIR = os.path.join(ROOT_DIR, "logs")

    TOKEN = os.getenv("DISCORD_TOKEN")
    DATABASE_URL = os.getenv("DATABASE_URL")

    _data: dict = {}

    @classmethod
    def _read_config_file(cls) -> dict:
        with open(cls.CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)

    @classmethod
    def _write_config_file(cls, data: dict) -> None:
        with open(cls.CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)

    @classmethod
    def _apply_config(cls, data: dict) -> None:
        cls._data = data

        roles = data.get("roles", {})
        cls.STAGE_1_ROLE_ID = roles.get("stage_1_id", 0)
        cls.STAGE_2_ROLE_ID = roles.get("stage_2_id", 0)
        cls.BASIC_MEMBER_ROLE_ID = roles.get("basic_member_role_id", 0)
        cls.BASIC_MEMBER_EXCLUDED_ROLES = roles.get("basic_member_excluded_roles", [])
        cls.ELITE_EXCLUDE_ROLE_ID = roles.get("elite_exclude_role_id", 0)

        cls.ELITE_ROLES = data.get("elite_roles", {})

        channels = data.get("channels", {})
        cls.GUILD_ID = channels.get("guild_id", 0)
        cls.ADMIN_CHANNEL_ID = channels.get("admin_id", 0)
        cls.STATS_CHANNEL_ID = channels.get("stats_id", 0)
        cls.AFK_CHANNEL_ID = channels.get("afk_id", 0)
        cls.EXCLUDED_CHANNELS = channels.get("excluded", [])

        thresholds = data.get("thresholds", {})
        cls.STAGE_1_DAYS = thresholds.get("stage_1_days", 14)
        cls.STAGE_2_GRACE_DAYS = thresholds.get("stage_2_grace_days", 7)
        cls.INACTIVE_GAME_DAYS = thresholds.get("inactive_game_days", 30)
        cls.SOCIAL_STATS_DAYS = thresholds.get("social_stats_days", 30)
        cls.CHECK_INTERVAL_HOURS = thresholds.get("check_interval_hours", 12)
        cls.ELITE_WIN_THRESHOLD = thresholds.get("elites_win_threshold", 5)
        cls.VARIETY_MIN_MINUTES = thresholds.get("variety_min_minutes", 30)
        cls.BASIC_MEMBER_THRESHOLD_MINS = thresholds.get("basic_member_time_threshold_minutes", 15)

        scoring = data.get("scoring", {})
        cls.POINTS_MESSAGE_BASE = scoring.get("points_message_base", 1)
        cls.POINTS_MESSAGE_SCALE = scoring.get("points_message_scale", 10)
        cls.POINTS_MESSAGE_MAX = scoring.get("points_message_max", 100)
        cls.POINTS_REACTION = scoring.get("points_reaction", 5)
        cls.POINTS_VOICE = scoring.get("points_voice_per_min", 2)
        cls.POINTS_STREAM_BONUS = scoring.get("points_voice_streaming_bonus", 2)
        cls.POINTS_VIDEO_BONUS = scoring.get("points_voice_video_bonus", 1)
        cls.POINTS_MEDIA_BONUS = scoring.get("points_media_bonus", 5)

        ui = data.get("ui", {})
        cls.PREFIX = ui.get("prefix", "!")
        cls.SUFFIX = ui.get("suffix", "")
        cls.LEADERBOARD_LIMIT = ui.get("leaderboard_limit", 10)
        cls.REPORT_LOG_LIMIT = ui.get("report_log_limit", 300)
        cls.DEFAULT_GAMES = ui.get("default_games", {})
        cls.LANGUAGE = ui.get("language", "hu")
        cls.GAME_ROLE_PREFIX = ui.get("game_role_prefix", "Player: ")
        cls.PRESENCE_ROTATION_MINUTES = ui.get("presence_rotation_minutes", 5)
        cls.PRESENCE_ROTATION = ui.get("presence_rotation", ["stats", "sassy", "help"])

        cls.EMOJIS = data.get("emojis", {})
        cls.REACTION_ROLES = data.get("reaction_roles", [])
        notif_defaults = data.get("notification_defaults", {})
        cls.WELCOME = {**notif_defaults, **data.get("welcome", {})}
        cls.LEAVE = {**notif_defaults, **data.get("leave", {})}
        cls.BOOST = {**notif_defaults, **data.get("boost", {})}
        cls.LOGGING = data.get("logging", {})

        cls.COLOR_PRIMARY = parse_color(ui.get("color_primary"), 0x3498DB)
        cls.COLOR_SUCCESS = parse_color(ui.get("color_success"), 0x2ECC71)
        cls.COLOR_WARNING = parse_color(ui.get("color_warning"), 0xFEE75C)
        cls.COLOR_DANGER = parse_color(ui.get("color_danger"), 0xED4245)
        cls.COLOR_ACCENT = parse_color(ui.get("color_accent"), 0xEB459E)
        cls.DEFAULT_STREAM_NAME = ui.get("default_stream_name", "Screen")

        media = data.get("media", {})
        cls.MEDIA_PATTERNS = media.get("patterns", list(_DEFAULT_MEDIA_PATTERNS))

        user_mapping = data.get("user_mapping", {})
        cls.USER_MAPPING = {int(k): int(v) for k, v in user_mapping.items()}

    @classmethod
    def initialize(cls) -> None:
        try:
            data = cls._read_config_file()
        except Exception as e:
            log.error(f"Error loading {cls.CONFIG_PATH}: {e}")
            data = {}
        cls._apply_config(data)

    @classmethod
    def reload(cls) -> bool:
        """Reload all settings from config/config.json."""
        try:
            data = cls._read_config_file()
            cls._apply_config(data)
            return True
        except Exception as e:
            log.error(f"Error reloading {cls.CONFIG_PATH}: {e}")
            return False

    @classmethod
    def get_main_id(cls, user_id: int) -> int:
        """Resolve an alt account ID to its main user ID (or return user_id)."""
        return cls.USER_MAPPING.get(user_id, user_id)

    @classmethod
    def update_user_mapping(cls, alt_id: int, main_id: int) -> bool:
        """Add or update an alt-to-main account mapping and persist it to config.json."""
        cls.USER_MAPPING[alt_id] = main_id
        cls._data.setdefault("user_mapping", {})[str(alt_id)] = main_id
        try:
            cls._write_config_file(cls._data)
            return True
        except Exception as e:
            log.error(f"Error saving {cls.CONFIG_PATH}: {e}")
            return False

    @classmethod
    def update_elite_role_ids(cls, updates: dict[str, int]) -> bool:
        """Persist newly created elite role IDs into config.json and refresh memory."""
        if not updates:
            return True
        try:
            data = cls._read_config_file()
            elite_roles = data.setdefault("elite_roles", {})
            for key, role_id in updates.items():
                if key in elite_roles and isinstance(elite_roles[key], dict):
                    elite_roles[key]["role_id"] = role_id
            cls._write_config_file(data)
            cls._apply_config(data)
            return True
        except Exception as e:
            log.error(f"Error updating elite role IDs in {cls.CONFIG_PATH}: {e}")
            return False

    @classmethod
    def validate(cls) -> str | None:
        if not cls.TOKEN:
            return "DISCORD_TOKEN is missing from .env"
        if cls.STAGE_1_ROLE_ID == 0 or cls.STAGE_2_ROLE_ID == 0:
            return "Role IDs are not set in config/config.json"
        return None


Config.initialize()

