"""Startup configuration validation for environment variables and domain JSON configs."""

import re

_VALID_PRESENCE_CATEGORIES = frozenset({"stats", "elites", "games", "sassy"})
_VALID_BUTTON_STYLES = frozenset({"primary", "secondary", "success", "danger", "blurple", "grey", "gray", "green", "red"})


def _validate_reaction_roles(reaction_roles: list) -> str | None:
    seen_rr_ids: set[str] = set()
    for idx, panel in enumerate(reaction_roles):
        if not isinstance(panel, dict):
            return f"reaction_roles[{idx}] must be an object in config/reaction_roles.json"
        if panel.get("enabled", True) is False:
            continue
        ident = panel.get("identifier")
        if not isinstance(ident, str) or not ident.strip():
            return f"reaction_roles[{idx}] is missing a non-empty 'identifier'"
        if ident in seen_rr_ids:
            return f"Duplicate reaction role panel identifier {ident!r}"
        seen_rr_ids.add(ident)
        channel_id = panel.get("channel_id")
        if not isinstance(channel_id, int) or isinstance(channel_id, bool) or channel_id <= 0:
            return f"Reaction role panel {ident!r} is missing a valid positive integer 'channel_id'"
        mode = panel.get("mode")
        if mode not in ("reactions", "buttons"):
            return f"Reaction role panel {ident!r} has invalid mode {mode!r} (expected 'reactions' or 'buttons')"
        if mode == "buttons":
            for m_idx, mapping in enumerate(panel.get("mappings", ())):
                if not isinstance(mapping, dict):
                    return f"Reaction role panel {ident!r} mapping[{m_idx}] must be an object"
                style = str(mapping.get("style", "secondary")).lower()
                if style not in _VALID_BUTTON_STYLES:
                    return f"Reaction role panel {ident!r} mapping[{m_idx}] has invalid button style {style!r}"
    return None


def validate_config(cfg) -> str | None:
    """Validate loaded Config fields and cross-file invariants, returning an error message or None."""
    if not cfg.TOKEN:
        return "DISCORD_TOKEN is missing from .env"
    if not cfg.DATABASE_URL:
        return "DATABASE_URL is missing from .env"
    if not isinstance(cfg.GUILD_ID, int) or isinstance(cfg.GUILD_ID, bool) or cfg.GUILD_ID <= 0:
        return "channels.guild_id must be a positive integer in config/bot.json"

    s1_ok = cfg.STAGE_1_ROLE_ID != 0 or isinstance(cfg.ROLE_SYNC.get("stage_1"), dict)
    s2_ok = cfg.STAGE_2_ROLE_ID != 0 or isinstance(cfg.ROLE_SYNC.get("stage_2"), dict)
    if not s1_ok or not s2_ok:
        return "Role IDs are not set in config/bot.json"
    if cfg.BASIC_MEMBER_THRESHOLD_MINS > 0:
        basic_ok = cfg.BASIC_MEMBER_ROLE_ID != 0 or isinstance(cfg.ROLE_SYNC.get("basic_member"), dict)
        if not basic_ok:
            return "basic_member_role_id (or role_sync.basic_member) must be set when basic_member_time_threshold_minutes > 0"
    if cfg.POINTS_MESSAGE_SCALE <= 0:
        return "scoring.points_message_scale must be positive in config/activity.json"
    if cfg.CHECK_INTERVAL_HOURS <= 0:
        return "thresholds.check_interval_hours must be positive in config/activity.json"
    if cfg.PRESENCE_ROTATION_MINUTES <= 0:
        return "ui.presence_rotation_minutes must be positive in config/bot.json"
    if cfg.LEADERBOARD_LIMIT <= 0 or cfg.REPORT_LOG_LIMIT <= 0:
        return "ui.leaderboard_limit and ui.report_log_limit must be positive in config/bot.json"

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
        if alt_id == main_id:
            return f"Self-mapping detected in user_mapping for {alt_id}"
        if main_id in cfg.USER_MAPPING:
            return f"Chained/cyclic user_mapping detected: {alt_id} -> {main_id} -> {cfg.USER_MAPPING[main_id]}"

    return _validate_reaction_roles(cfg.REACTION_ROLES)

