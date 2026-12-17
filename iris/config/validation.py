"""Startup configuration validation for environment variables and domain JSON configs."""

import re
from typing import TypeGuard

import discord

from iris.utils.formatting import is_hex_color, parse_color

_VALID_PRESENCE_CATEGORIES = frozenset({"stats", "elites", "games", "sassy"})
_VALID_BUTTON_STYLES = frozenset({"primary", "secondary", "success", "danger", "blurple", "grey", "gray", "green", "red"})
_VALID_NOTIF_MODES = frozenset({"image", "embed"})
_VALID_ROLE_SYNC_KEYS = frozenset({"stage_1", "stage_2", "basic_member"})
_VALID_ELITE_KEYS = frozenset({"spotify", "godgamer", "variety", "streamer", "media", "hall_of_fame", "retired_names"})
_VALID_LOG_EVENTS = frozenset({
    "message_delete",
    "message_edit",
    "member_join",
    "member_leave",
    "member_ban",
    "member_unban",
    "member_update",
    "role_create",
    "role_delete",
    "role_update",
    "emoji_create",
    "emoji_delete",
    "emoji_update",
    "channel_create",
    "channel_delete",
    "channel_update",
    "voice_join",
    "voice_leave",
    "voice_switch",
    "command_logs",
})
_CARD_COLOR_KEYS = (
    "card_main_color",
    "card_sub_color",
    "card_bg_color",
    "avatar_ring_color",
    "overlay_color",
)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_positive_int(value: object) -> TypeGuard[int]:
    return _is_int(value) and value > 0


def _is_non_negative_int(value: object) -> TypeGuard[int]:
    return _is_int(value) and value >= 0


def _is_valid_role_sync_entry(role_sync: dict, key: str) -> bool:
    entry = role_sync.get(key)
    if not isinstance(entry, dict) or entry.get("enabled", True) is False:
        return False
    name = entry.get("name")
    return isinstance(name, str) and bool(name.strip())


def _validate_role_sync(role_sync: dict) -> str | None:
    if not isinstance(role_sync, dict):
        return "roles.role_sync must be an object in config/bot.json"
    for key, entry in role_sync.items():
        if key not in _VALID_ROLE_SYNC_KEYS:
            return f"Unknown roles.role_sync key {key!r} in config/bot.json"
        if not isinstance(entry, dict):
            return f"roles.role_sync.{key} must be an object in config/bot.json"
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            return f"roles.role_sync.{key}.enabled must be a boolean in config/bot.json"
        if enabled:
            name = entry.get("name")
            if not isinstance(name, str) or not name.strip():
                return f"roles.role_sync.{key}.name must be a non-empty string in config/bot.json"
        if "color" in entry and entry["color"] is not None:
            try:
                parse_color(entry["color"], strict=True)
            except ValueError as e:
                return f"roles.role_sync.{key}.color is invalid in config/bot.json: {e}"
    return None


def _validate_elites(elite_roles: dict) -> str | None:
    if not isinstance(elite_roles, dict):
        return "config/elites.json must be a JSON object"
    retired = elite_roles.get("retired_names")
    if retired is not None and (
        not isinstance(retired, list) or any(not isinstance(n, str) or not n.strip() for n in retired)
    ):
        return "elites.retired_names must be a list of non-empty strings in config/elites.json"
    for elite_key, elite_cfg in elite_roles.items():
        if elite_key not in _VALID_ELITE_KEYS:
            return f"Unknown elites key {elite_key!r} in config/elites.json"
        if elite_key == "retired_names":
            continue
        if not isinstance(elite_cfg, dict):
            return f"elites.{elite_key} must be an object in config/elites.json"
        if "enabled" in elite_cfg and not isinstance(elite_cfg["enabled"], bool):
            return f"elites.{elite_key}.enabled must be a boolean in config/elites.json"
        if "role_id" in elite_cfg and not _is_non_negative_int(elite_cfg["role_id"]):
            return f"elites.{elite_key}.role_id must be a non-negative integer in config/elites.json"
        name = elite_cfg.get("name")
        if not isinstance(name, str) or not name.strip():
            return f"elites.{elite_key}.name must be a non-empty string in config/elites.json"
        prev_names = elite_cfg.get("previous_names")
        if prev_names is not None and (
            not isinstance(prev_names, list) or any(not isinstance(p, str) or not p.strip() for p in prev_names)
        ):
            return f"elites.{elite_key}.previous_names must be a list of non-empty strings in config/elites.json"
        if "color" in elite_cfg and elite_cfg["color"] not in (None, ""):
            try:
                parse_color(elite_cfg["color"], strict=True)
            except ValueError as e:
                return f"elites.{elite_key}.color is invalid in config/elites.json: {e}"
    return None


def _validate_notifications(cfg) -> str | None:
    for notif_key, notif_cfg in (("welcome", cfg.WELCOME), ("leave", cfg.LEAVE), ("boost", cfg.BOOST)):
        if not isinstance(notif_cfg, dict):
            return f"{notif_key} must be an object in config/notifications.json"
        if "enabled" in notif_cfg and not isinstance(notif_cfg["enabled"], bool):
            return f"{notif_key}.enabled must be a boolean in config/notifications.json"
        if "mode" in notif_cfg and notif_cfg["mode"] not in _VALID_NOTIF_MODES:
            return f"{notif_key}.mode must be 'image' or 'embed' in config/notifications.json"
        if "channel_id" in notif_cfg and not _is_non_negative_int(notif_cfg["channel_id"]):
            return f"{notif_key}.channel_id must be a non-negative integer in config/notifications.json"
        if notif_cfg.get("enabled") is True and not _is_positive_int(notif_cfg.get("channel_id")):
            return f"{notif_key}.channel_id must be a positive integer when enabled is true in config/notifications.json"
        if "fields" in notif_cfg:
            fields = notif_cfg["fields"]
            if not isinstance(fields, list):
                return f"{notif_key}.fields must be a list in config/notifications.json"
            for idx, field in enumerate(fields):
                if not isinstance(field, dict):
                    return f"{notif_key}.fields[{idx}] must be an object in config/notifications.json"
                f_name = field.get("name")
                f_val = field.get("value")
                if not isinstance(f_name, str) or not f_name.strip():
                    return f"{notif_key}.fields[{idx}].name must be a non-empty string in config/notifications.json"
                if not isinstance(f_val, str) or not f_val.strip():
                    return f"{notif_key}.fields[{idx}].value must be a non-empty string in config/notifications.json"
                if "inline" in field and not isinstance(field["inline"], bool):
                    return f"{notif_key}.fields[{idx}].inline must be a boolean in config/notifications.json"
        if "images" in notif_cfg:
            imgs = notif_cfg["images"]
            if not isinstance(imgs, list) or any(not isinstance(i, str) for i in imgs):
                return f"{notif_key}.images must be a list of strings in config/notifications.json"
        if "color" in notif_cfg and notif_cfg["color"] not in (None, ""):
            try:
                parse_color(notif_cfg["color"], strict=True)
            except ValueError as e:
                return f"{notif_key}.color is invalid in config/notifications.json: {e}"
        for color_key in _CARD_COLOR_KEYS:
            val = notif_cfg.get(color_key)
            if val not in (None, "") and (not isinstance(val, str) or not is_hex_color(val.strip())):
                return f"{notif_key}.{color_key} must be a 6- or 8-digit hex color in config/notifications.json (got {val!r})"
        for pos_key in ("card_width", "card_height", "avatar_size", "font_size_main", "font_size_sub"):
            if pos_key in notif_cfg and not _is_positive_int(notif_cfg[pos_key]):
                return f"{notif_key}.{pos_key} must be a positive integer in config/notifications.json"
        for non_neg_key in ("card_padding_x", "card_padding_y", "text_margin_top", "text_spacing"):
            if non_neg_key in notif_cfg and not _is_non_negative_int(notif_cfg[non_neg_key]):
                return f"{notif_key}.{non_neg_key} must be a non-negative integer in config/notifications.json"
        if "overlay_opacity" in notif_cfg:
            op = notif_cfg["overlay_opacity"]
            if not _is_int(op) or not (0 <= op <= 255):
                return f"{notif_key}.overlay_opacity must be 0..255 in config/notifications.json"
    return None


def _validate_logging(logging_cfg: dict) -> str | None:
    if not isinstance(logging_cfg, dict):
        return "config/logging.json must be a JSON object"
    for flag in ("enabled", "log_self", "log_bots"):
        if flag in logging_cfg and not isinstance(logging_cfg[flag], bool):
            return f"logging.{flag} must be a boolean in config/logging.json"
    if "global_channel_id" in logging_cfg and not _is_non_negative_int(logging_cfg["global_channel_id"]):
        return "logging.global_channel_id must be a non-negative integer in config/logging.json"

    telem = logging_cfg.get("db_telemetry")
    if telem is not None:
        if not isinstance(telem, dict):
            return "logging.db_telemetry must be an object in config/logging.json"
        if "enabled" in telem and not isinstance(telem["enabled"], bool):
            return "logging.db_telemetry.enabled must be a boolean in config/logging.json"
        for ms_key in ("slow_query_ms", "slow_acquire_ms"):
            if ms_key in telem and (not _is_number(telem[ms_key]) or telem[ms_key] < 0):
                return f"logging.db_telemetry.{ms_key} must be a non-negative number in config/logging.json"

    archive = logging_cfg.get("archive")
    if archive is not None:
        if not isinstance(archive, dict):
            return "logging.archive must be an object in config/logging.json"
        if "enabled" in archive and not isinstance(archive["enabled"], bool):
            return "logging.archive.enabled must be a boolean in config/logging.json"
        if "retention_days" in archive and not _is_non_negative_int(archive["retention_days"]):
            return "logging.archive.retention_days must be a non-negative integer in config/logging.json"
        hist = archive.get("historical_sync")
        if hist is not None:
            if not isinstance(hist, dict):
                return "logging.archive.historical_sync must be an object in config/logging.json"
            if "enabled" in hist and not isinstance(hist["enabled"], bool):
                return "logging.archive.historical_sync.enabled must be a boolean in config/logging.json"
            if "delay_seconds" in hist and (not _is_number(hist["delay_seconds"]) or hist["delay_seconds"] < 1):
                return "logging.archive.historical_sync.delay_seconds must be >= 1 in config/logging.json"
            if "batch_size" in hist and not _is_non_negative_int(hist["batch_size"]):
                return "logging.archive.historical_sync.batch_size must be a non-negative integer in config/logging.json"

    events = logging_cfg.get("events")
    if events is not None:
        if not isinstance(events, dict):
            return "logging.events must be an object in config/logging.json"
        for ev_name, ev_cfg in events.items():
            if ev_name not in _VALID_LOG_EVENTS:
                return f"Unknown logging.events key {ev_name!r} in config/logging.json"
            if not isinstance(ev_cfg, dict):
                return f"logging.events.{ev_name} must be an object in config/logging.json"
            if "enabled" in ev_cfg and not isinstance(ev_cfg["enabled"], bool):
                return f"logging.events.{ev_name}.enabled must be a boolean in config/logging.json"
            cid = ev_cfg.get("channel_id")
            if cid is not None and not _is_positive_int(cid):
                return f"logging.events.{ev_name}.channel_id must be null or a positive integer in config/logging.json"
    return None


def _validate_emojis(emojis_cfg: dict) -> str | None:
    if not isinstance(emojis_cfg, dict):
        return "config/emojis.json must be a JSON object"
    for key, val in emojis_cfg.items():
        if not isinstance(key, str) or not key.strip():
            return f"Invalid key {key!r} in config/emojis.json"
        if not isinstance(val, str) or not val.strip():
            return f"Emoji value for {key!r} must be a non-empty string in config/emojis.json"
        parsed = discord.PartialEmoji.from_str(val)
        if val.startswith("<") and parsed.id is None:
            return f"Malformed custom emoji for {key!r} in config/emojis.json: {val!r}"
    return None


def _validate_reaction_roles(reaction_roles: list) -> str | None:
    if not isinstance(reaction_roles, list):
        return "config/reaction_roles.json must be a JSON array"
    seen_rr_ids: set[str] = set()
    for idx, panel in enumerate(reaction_roles):
        if not isinstance(panel, dict):
            return f"reaction_roles[{idx}] must be an object in config/reaction_roles.json"
        enabled = panel.get("enabled", True)
        if not isinstance(enabled, bool):
            return f"reaction_roles[{idx}].enabled must be a boolean in config/reaction_roles.json"
        mappings = panel.get("mappings")
        if enabled is False:
            if mappings is not None and not isinstance(mappings, list):
                return f"reaction_roles[{idx}].mappings must be a list in config/reaction_roles.json"
            continue
        ident = panel.get("identifier")
        if not isinstance(ident, str) or not ident.strip():
            return f"reaction_roles[{idx}] is missing a non-empty 'identifier'"
        if ident in seen_rr_ids:
            return f"Duplicate reaction role panel identifier {ident!r}"
        seen_rr_ids.add(ident)
        if "color" in panel and panel["color"] not in (None, ""):
            try:
                parse_color(panel["color"], strict=True)
            except ValueError as e:
                return f"Reaction role panel {ident!r} has invalid 'color': {e}"
        channel_id = panel.get("channel_id")
        if not _is_positive_int(channel_id):
            return f"Reaction role panel {ident!r} is missing a valid positive integer 'channel_id'"
        mode = panel.get("mode")
        if mode not in ("reactions", "buttons"):
            return f"Reaction role panel {ident!r} has invalid mode {mode!r} (expected 'reactions' or 'buttons')"

        if not isinstance(mappings, list):
            return f"Reaction role panel {ident!r} 'mappings' must be a list"

        if mode == "buttons":
            raw_row_size = panel.get("row_size", 5)
            if not _is_int(raw_row_size) or not (1 <= raw_row_size <= 5):
                return f"Reaction role panel {ident!r} has invalid 'row_size' {raw_row_size!r} (expected 1..5)"
            max_buttons = min(25, raw_row_size * 5)
            if len(mappings) > max_buttons:
                return (
                    f"Reaction role panel {ident!r} defines {len(mappings)} button mappings, "
                    f"exceeding Discord's limit of 5 action rows ({max_buttons} buttons at row_size={raw_row_size})"
                )

        seen_button_role_ids: set[int] = set()
        seen_button_role_names: set[str] = set()

        for m_idx, mapping in enumerate(mappings):
            if not isinstance(mapping, dict):
                return f"Reaction role panel {ident!r} mapping[{m_idx}] must be an object"
            rid = mapping.get("role_id")
            rname = mapping.get("role_name")
            has_role = _is_positive_int(rid) or (isinstance(rname, str) and bool(rname.strip()))
            if not has_role:
                return (
                    f"Reaction role panel {ident!r} mapping[{m_idx}] must define a positive 'role_id' or 'role_name'"
                )
            if rid is not None and not _is_non_negative_int(rid):
                return f"Reaction role panel {ident!r} mapping[{m_idx}] has invalid 'role_id' {rid!r}"
            if mode == "buttons":
                style = str(mapping.get("style", "secondary")).lower()
                if style not in _VALID_BUTTON_STYLES:
                    return f"Reaction role panel {ident!r} mapping[{m_idx}] has invalid button style {style!r}"
                label = mapping.get("label")
                emoji = mapping.get("emoji")
                has_label = isinstance(label, str) and bool(label.strip())
                has_concrete_emoji = isinstance(emoji, str) and bool(emoji.strip())
                if not has_label and not has_concrete_emoji:
                    return (
                        f"Reaction role panel {ident!r} mapping[{m_idx}] in 'buttons' mode "
                        f"must define 'label' or 'emoji'"
                    )
                if _is_positive_int(rid):
                    rid_int = rid
                    if rid_int in seen_button_role_ids:
                        return f"Reaction role panel {ident!r} has duplicate role_id {rid_int} in 'buttons' mode"
                    seen_button_role_ids.add(rid_int)
                elif isinstance(rname, str) and rname.strip():
                    norm_rname = rname.strip().lower()
                    if norm_rname in seen_button_role_names:
                        return f"Reaction role panel {ident!r} has duplicate role_name {rname!r} in 'buttons' mode"
                    seen_button_role_names.add(norm_rname)
            else:
                emoji = mapping.get("emoji")
                emoji_name = mapping.get("emoji_name")
                has_emoji = (isinstance(emoji, str) and bool(emoji.strip())) or (
                    isinstance(emoji_name, str) and bool(emoji_name.strip())
                )
                if not has_emoji:
                    return (
                        f"Reaction role panel {ident!r} mapping[{m_idx}] in 'reactions' mode "
                        f"must define 'emoji' or 'emoji_name'"
                    )
    return None


def validate_domain_config(cfg) -> str | None:
    """Validate domain JSON settings and cross-file invariants, returning an error message or None."""
    if not _is_positive_int(cfg.GUILD_ID):
        return "channels.guild_id must be a positive integer in config/bot.json"
    if not _is_non_negative_int(cfg.AFK_CHANNEL_ID):
        return "channels.afk_id must be a non-negative integer in config/bot.json"
    if not _is_non_negative_int(cfg.ELITE_EXCLUDE_ROLE_ID):
        return "roles.elite_exclude_role_id must be a non-negative integer in config/bot.json"

    for ch_id in cfg.EXCLUDED_CHANNELS:
        if not _is_positive_int(ch_id):
            return f"channels.excluded entries must be positive integers in config/bot.json (got {ch_id!r})"
    for rid in cfg.BASIC_MEMBER_EXCLUDED_ROLES:
        if not _is_positive_int(rid):
            return f"roles.basic_member_excluded_roles entries must be positive integers (got {rid!r})"

    role_sync_err = _validate_role_sync(cfg.ROLE_SYNC)
    if role_sync_err:
        return role_sync_err

    if not _is_non_negative_int(cfg.STAGE_1_ROLE_ID) or not _is_non_negative_int(cfg.STAGE_2_ROLE_ID):
        return "roles.stage_1_id and roles.stage_2_id must be non-negative integers in config/bot.json"
    s1_ok = cfg.STAGE_1_ROLE_ID > 0 or _is_valid_role_sync_entry(cfg.ROLE_SYNC, "stage_1")
    s2_ok = cfg.STAGE_2_ROLE_ID > 0 or _is_valid_role_sync_entry(cfg.ROLE_SYNC, "stage_2")
    if not s1_ok or not s2_ok:
        return "Role IDs (or non-empty role_sync entries) are not set in config/bot.json"

    if not _is_non_negative_int(cfg.BASIC_MEMBER_ROLE_ID):
        return "roles.basic_member_role_id must be a non-negative integer in config/bot.json"
    if cfg.BASIC_MEMBER_THRESHOLD_MINS > 0:
        basic_ok = cfg.BASIC_MEMBER_ROLE_ID > 0 or _is_valid_role_sync_entry(cfg.ROLE_SYNC, "basic_member")
        if not basic_ok:
            return "basic_member_role_id (or role_sync.basic_member) must be set when basic_member_time_threshold_minutes > 0"

    if not isinstance(cfg.PREFIX, str) or not cfg.PREFIX.strip():
        return "ui.prefix must be a non-empty string in config/bot.json"
    if not isinstance(cfg.SUFFIX, str):
        return "ui.suffix must be a string in config/bot.json"
    if not isinstance(cfg.LANGUAGE, str) or not cfg.LANGUAGE.strip():
        return "ui.language must be a non-empty string in config/bot.json"
    if not isinstance(cfg.GAME_ROLE_PREFIX, str):
        return "ui.game_role_prefix must be a string in config/bot.json"
    if not isinstance(cfg.DEFAULT_STREAM_NAME, str) or not cfg.DEFAULT_STREAM_NAME.strip():
        return "ui.default_stream_name must be a non-empty string in config/bot.json"

    if not _is_positive_int(cfg.STAGE_1_DAYS) or not _is_positive_int(cfg.STAGE_2_GRACE_DAYS):
        return "thresholds.stage_1_days and thresholds.stage_2_grace_days must be positive in config/activity.json"
    if not _is_positive_int(cfg.INACTIVE_GAME_DAYS) or not _is_positive_int(cfg.SOCIAL_STATS_DAYS):
        return "thresholds.inactive_game_days and thresholds.social_stats_days must be positive in config/activity.json"
    if not _is_positive_int(cfg.ELITE_WIN_THRESHOLD):
        return "thresholds.elites_win_threshold must be positive in config/activity.json"
    if not _is_number(cfg.VARIETY_MIN_MINUTES) or cfg.VARIETY_MIN_MINUTES < 0:
        return "thresholds.variety_min_minutes must be non-negative in config/activity.json"
    if not _is_number(cfg.BASIC_MEMBER_THRESHOLD_MINS) or cfg.BASIC_MEMBER_THRESHOLD_MINS < 0:
        return "thresholds.basic_member_time_threshold_minutes must be non-negative in config/activity.json"
    if not _is_number(cfg.POINTS_MESSAGE_SCALE) or cfg.POINTS_MESSAGE_SCALE <= 0:
        return "scoring.points_message_scale must be positive in config/activity.json"
    for attr, field_name in (
        ("POINTS_MESSAGE_BASE", "scoring.points_message_base"),
        ("POINTS_MESSAGE_MAX", "scoring.points_message_max"),
        ("MESSAGE_DUPLICATE_WINDOW_SECONDS", "scoring.message_duplicate_window_seconds"),
        ("POINTS_REACTION", "scoring.points_reaction"),
        ("REACTION_COOLDOWN_SECONDS", "scoring.reaction_cooldown_seconds"),
        ("POINTS_VOICE", "scoring.points_voice_per_min"),
        ("POINTS_STREAM_BONUS", "scoring.points_voice_streaming_bonus"),
        ("POINTS_VIDEO_BONUS", "scoring.points_voice_video_bonus"),
        ("POINTS_MEDIA_BONUS", "scoring.points_media_bonus"),
    ):
        val = getattr(cfg, attr)
        if not _is_number(val) or val < 0:
            return f"{field_name} must be a non-negative number in config/activity.json"
    if not _is_number(cfg.CHECK_INTERVAL_HOURS) or cfg.CHECK_INTERVAL_HOURS <= 0:
        return "thresholds.check_interval_hours must be positive in config/activity.json"
    if not _is_number(cfg.PRESENCE_ROTATION_MINUTES) or cfg.PRESENCE_ROTATION_MINUTES <= 0:
        return "ui.presence_rotation_minutes must be positive in config/bot.json"
    if not _is_positive_int(cfg.LEADERBOARD_LIMIT) or not _is_positive_int(cfg.REPORT_LOG_LIMIT):
        return "ui.leaderboard_limit and ui.report_log_limit must be positive in config/bot.json"
    if cfg.LEADERBOARD_LIMIT > 15:
        return "ui.leaderboard_limit must be <= 15 to fit within Discord's 40-component V2 limit"

    for game_sub, game_role in cfg.DEFAULT_GAMES.items():
        if not isinstance(game_sub, str) or not game_sub.strip() or not isinstance(game_role, str) or not game_role.strip():
            return "ui.default_games entries must map non-empty strings in config/bot.json"

    elites_err = _validate_elites(cfg.ELITE_ROLES)
    if elites_err:
        return elites_err

    notif_err = _validate_notifications(cfg)
    if notif_err:
        return notif_err

    logging_err = _validate_logging(cfg.LOGGING)
    if logging_err:
        return logging_err

    emojis_err = _validate_emojis(cfg.EMOJIS)
    if emojis_err:
        return emojis_err

    for cat in cfg.PRESENCE_ROTATION:
        if cat not in _VALID_PRESENCE_CATEGORIES:
            return f"Invalid ui.presence_rotation entry {cat!r} in config/bot.json"

    for idx, pattern in enumerate(cfg.MEDIA_PATTERNS):
        if not isinstance(pattern, str):
            return f"media.patterns[{idx}] must be a regex string in config/bot.json"
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            return f"Invalid regex in media.patterns[{idx}] ({pattern!r}): {e}"

    for alt_id, main_id in cfg.USER_MAPPING.items():
        if not _is_positive_int(alt_id) or not _is_positive_int(main_id):
            return f"user_mapping IDs must be positive integers (got {alt_id!r} -> {main_id!r})"
        if alt_id == main_id:
            return f"Self-mapping detected in user_mapping for {alt_id}"
        if main_id in cfg.USER_MAPPING:
            return f"Chained/cyclic user_mapping detected: {alt_id} -> {main_id} -> {cfg.USER_MAPPING[main_id]}"

    return _validate_reaction_roles(cfg.REACTION_ROLES)


def validate_config(cfg) -> str | None:
    """Validate required environment tokens and all domain JSON configuration invariants."""
    if not cfg.TOKEN:
        return "DISCORD_TOKEN is missing from .env"
    if not cfg.DATABASE_URL:
        return "DATABASE_URL is missing from .env"
    return validate_domain_config(cfg)
