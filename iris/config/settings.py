"""Centralized configuration loader for environment variables and domain JSON configs."""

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
    CONFIG_DIR = os.path.join(ROOT_DIR, "config")
    LOCALES_DIR = os.path.join(CONFIG_DIR, "locales")
    ASSETS_DIR = os.path.join(ROOT_DIR, "assets")
    FONTS_DIR = os.path.join(ASSETS_DIR, "fonts")
    LOGS_DIR = os.path.join(ROOT_DIR, "logs")

    TOKEN = os.getenv("DISCORD_TOKEN")
    DATABASE_URL = os.getenv("DATABASE_URL")

    @classmethod
    def _config_path(cls, filename: str) -> str:
        return os.path.join(cls.CONFIG_DIR, filename)

    @classmethod
    def _read_json(cls, filename: str, default=None):
        path = cls._config_path(filename)
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log.error(f"Error loading required config {path}: {e}", exc_info=True)
            raise

    @classmethod
    def _write_json(cls, filename: str, data) -> None:
        path = cls._config_path(filename)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
            f.write("\n")

    @classmethod
    def _load_all(cls) -> None:
        bot_data = cls._read_json("bot.json", {})
        activity_data = cls._read_json("activity.json", {})
        elites_data = cls._read_json("elites.json", {})
        notif_data = cls._read_json("notifications.json", {})
        reaction_roles_data = cls._read_json("reaction_roles.json", [])
        logging_data = cls._read_json("logging.json", {})
        emojis_data = cls._read_json("emojis.json", {})

        bot_cfg = bot_data if isinstance(bot_data, dict) else {}

        roles = bot_cfg.get("roles", {})
        cls.STAGE_1_ROLE_ID = roles.get("stage_1_id", 0)
        cls.STAGE_2_ROLE_ID = roles.get("stage_2_id", 0)
        cls.BASIC_MEMBER_ROLE_ID = roles.get("basic_member_role_id", 0)
        cls.BASIC_MEMBER_EXCLUDED_ROLES = frozenset(roles.get("basic_member_excluded_roles", []))
        cls.ELITE_EXCLUDE_ROLE_ID = roles.get("elite_exclude_role_id", 0)
        raw_role_sync = roles.get("role_sync") or bot_cfg.get("role_sync") or {}
        cls.ROLE_SYNC = raw_role_sync if isinstance(raw_role_sync, dict) else {}

        channels = bot_cfg.get("channels", {})
        cls.GUILD_ID = channels.get("guild_id", 0)
        cls.ADMIN_CHANNEL_ID = channels.get("admin_id", 0)
        cls.AFK_CHANNEL_ID = channels.get("afk_id", 0)
        cls.EXCLUDED_CHANNELS = frozenset(channels.get("excluded", []))

        ui = bot_cfg.get("ui", {})
        cls.PREFIX = ui.get("prefix", "!")
        cls.SUFFIX = ui.get("suffix", "")
        cls.LEADERBOARD_LIMIT = ui.get("leaderboard_limit", 10)
        cls.REPORT_LOG_LIMIT = ui.get("report_log_limit", 300)
        cls.DEFAULT_GAMES = ui.get("default_games", {})
        cls.LANGUAGE = ui.get("language", "hu")
        cls.GAME_ROLE_PREFIX = ui.get("game_role_prefix", "Player: ")
        cls.PRESENCE_ROTATION_MINUTES = ui.get("presence_rotation_minutes", 5)
        cls.PRESENCE_ROTATION = ui.get("presence_rotation", ["stats", "sassy"])
        cls.COLOR_PRIMARY = parse_color(ui.get("color_primary"), 0x3498DB)
        cls.COLOR_SUCCESS = parse_color(ui.get("color_success"), 0x2ECC71)
        cls.COLOR_WARNING = parse_color(ui.get("color_warning"), 0xFEE75C)
        cls.COLOR_DANGER = parse_color(ui.get("color_danger"), 0xED4245)
        cls.COLOR_ACCENT = parse_color(ui.get("color_accent"), 0xEB459E)
        cls.DEFAULT_STREAM_NAME = ui.get("default_stream_name", "Screen")

        media = bot_cfg.get("media", {})
        cls.MEDIA_PATTERNS = media.get("patterns", list(_DEFAULT_MEDIA_PATTERNS))

        user_mapping = bot_cfg.get("user_mapping", {})
        cls.USER_MAPPING = {int(k): int(v) for k, v in user_mapping.items()}
        cls._rebuild_main_to_alts()

        thresholds = activity_data.get("thresholds", {})
        cls.STAGE_1_DAYS = thresholds.get("stage_1_days", 14)
        cls.STAGE_2_GRACE_DAYS = thresholds.get("stage_2_grace_days", 7)
        cls.INACTIVE_GAME_DAYS = thresholds.get("inactive_game_days", 30)
        cls.SOCIAL_STATS_DAYS = thresholds.get("social_stats_days", 30)
        cls.CHECK_INTERVAL_HOURS = thresholds.get("check_interval_hours", 12)
        cls.ELITE_WIN_THRESHOLD = thresholds.get("elites_win_threshold", 5)
        cls.VARIETY_MIN_MINUTES = thresholds.get("variety_min_minutes", 30)
        cls.BASIC_MEMBER_THRESHOLD_MINS = thresholds.get("basic_member_time_threshold_minutes", 15)

        scoring = activity_data.get("scoring", {})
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

        cls.ELITE_ROLES = elites_data if isinstance(elites_data, dict) else {}

        notif_defaults = notif_data.get("notification_defaults", {})
        cls.WELCOME = {**notif_defaults, **notif_data.get("welcome", {})}
        cls.LEAVE = {**notif_defaults, **notif_data.get("leave", {})}
        cls.BOOST = {**notif_defaults, **notif_data.get("boost", {})}

        cls.REACTION_ROLES = reaction_roles_data if isinstance(reaction_roles_data, list) else []
        cls.LOGGING = logging_data if isinstance(logging_data, dict) else {}
        cls.EMOJIS = emojis_data if isinstance(emojis_data, dict) else {}

    @classmethod
    def initialize(cls) -> None:
        cls._load_all()

    @classmethod
    def reload(cls) -> bool:
        """Reload all domain settings from config/*.json."""
        try:
            cls._load_all()
            return True
        except Exception as e:
            log.error(f"Error reloading configs: {e}", exc_info=True)
            return False

    @classmethod
    def _rebuild_main_to_alts(cls) -> None:
        grouped: dict[int, list[int]] = {}
        for alt_id, main_id in cls.USER_MAPPING.items():
            if alt_id != main_id:
                grouped.setdefault(main_id, []).append(alt_id)
        cls.MAIN_TO_ALTS: dict[int, tuple[int, ...]] = {
            mid: tuple(alts) for mid, alts in grouped.items()
        }
        cls._main_to_alts_src: dict[int, int] = dict(cls.USER_MAPPING)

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
    def update_elite_role_ids(cls, updates: dict[str, int]) -> bool:
        """Persist newly created elite role IDs into elites.json and refresh memory."""
        if not updates:
            return True
        try:
            elites = cls._read_json("elites.json", {})
            for key, role_id in updates.items():
                if key in elites and isinstance(elites[key], dict):
                    elites[key]["role_id"] = role_id
            cls._write_json("elites.json", elites)
            cls.ELITE_ROLES = elites
            return True
        except Exception as e:
            log.error(f"Error updating elite role IDs in elites.json: {e}", exc_info=True)
            return False

    @classmethod
    def update_bot_role_ids(cls, updates: dict[str, int]) -> bool:
        """Persist newly created system role IDs into bot.json and refresh memory."""
        if not updates:
            return True
        field_map = {
            "stage_1": ("stage_1_id", "STAGE_1_ROLE_ID"),
            "stage_2": ("stage_2_id", "STAGE_2_ROLE_ID"),
            "basic_member": ("basic_member_role_id", "BASIC_MEMBER_ROLE_ID"),
        }
        try:
            bot_data = cls._read_json("bot.json", {})
            roles = bot_data.setdefault("roles", {})
            for key, role_id in updates.items():
                if key in field_map:
                    json_key, attr_name = field_map[key]
                    roles[json_key] = role_id
                    setattr(cls, attr_name, role_id)
            cls._write_json("bot.json", bot_data)
            return True
        except Exception as e:
            log.error(f"Error updating system role IDs in bot.json: {e}", exc_info=True)
            return False

    @classmethod
    def validate(cls) -> str | None:
        if not cls.TOKEN:
            return "DISCORD_TOKEN is missing from .env"
        if not cls.DATABASE_URL:
            return "DATABASE_URL is missing from .env"
        s1_ok = cls.STAGE_1_ROLE_ID != 0 or isinstance(cls.ROLE_SYNC.get("stage_1"), dict)
        s2_ok = cls.STAGE_2_ROLE_ID != 0 or isinstance(cls.ROLE_SYNC.get("stage_2"), dict)
        if not s1_ok or not s2_ok:
            return "Role IDs are not set in config/bot.json"
        return None


Config.initialize()
