"""Startup configuration validation for environment variables and domain JSON configs."""

import re

_VALID_PRESENCE_CATEGORIES = frozenset({"stats", "elites", "games", "sassy"})
_VALID_BUTTON_STYLES = frozenset({"primary", "secondary", "success", "danger", "blurple", "grey", "gray", "green", "red"})


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_positive_int(value: object) -> bool:
    return _is_int(value) and value > 0  # type: ignore[operator]


def _is_non_negative_int(value: object) -> bool:
    return _is_int(value) and value >= 0  # type: ignore[operator]


def _is_valid_role_sync_entry(role_sync: dict, key: str) -> bool:
    entry = role_sync.get(key)
    if not isinstance(entry, dict) or entry.get("enabled", True) is False:
        return False
    name = entry.get("name")
    return isinstance(name, str) and bool(name.strip())


def _validate_reaction_roles(reaction_roles: list) -> str | None:
    seen_rr_ids: set[str] = set()
    for idx, panel in enumerate(reaction_roles):
        if not isinstance(panel, dict):
            return f"reaction_roles[{idx}] must be an object in config/reaction_roles.json"
        enabled = panel.get("enabled", True)
        if not isinstance(enabled, bool):
            return f"reaction_roles[{idx}].enabled must be a boolean in config/reaction_roles.json"
        if enabled is False:
            continue
        ident = panel.get("identifier")
        if not isinstance(ident, str) or not ident.strip():
            return f"reaction_roles[{idx}] is missing a non-empty 'identifier'"
        if ident in seen_rr_ids:
            return f"Duplicate reaction role panel identifier {ident!r}"
        seen_rr_ids.add(ident)
        channel_id = panel.get("channel_id")
        if not _is_positive_int(channel_id):
            return f"Reaction role panel {ident!r} is missing a valid positive integer 'channel_id'"
        mode = panel.get("mode")
        if mode not in ("reactions", "buttons"):
            return f"Reaction role panel {ident!r} has invalid mode {mode!r} (expected 'reactions' or 'buttons')"

        mappings = panel.get("mappings")
        if mappings is None:
            mappings = []
        if not isinstance(mappings, list):
            return f"Reaction role panel {ident!r} 'mappings' must be a list"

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


def validate_config(cfg) -> str | None:
    """Validate loaded Config fields and cross-file invariants, returning an error message or None."""
    if not cfg.TOKEN:
        return "DISCORD_TOKEN is missing from .env"
    if not cfg.DATABASE_URL:
        return "DATABASE_URL is missing from .env"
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

    if cfg.STAGE_1_DAYS <= 0 or cfg.STAGE_2_GRACE_DAYS <= 0:
        return "thresholds.stage_1_days and thresholds.stage_2_grace_days must be positive in config/activity.json"
    if cfg.INACTIVE_GAME_DAYS <= 0 or cfg.SOCIAL_STATS_DAYS <= 0:
        return "thresholds.inactive_game_days and thresholds.social_stats_days must be positive in config/activity.json"
    if cfg.ELITE_WIN_THRESHOLD <= 0:
        return "thresholds.elites_win_threshold must be positive in config/activity.json"
    if cfg.VARIETY_MIN_MINUTES < 0 or cfg.BASIC_MEMBER_THRESHOLD_MINS < 0:
        return "thresholds.variety_min_minutes and basic_member_time_threshold_minutes must be non-negative"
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

