"""Spotlight UI category metadata, metric formatting, personal progress, and LayoutViews."""

import datetime
from typing import Any

import discord

from iris.config import ELITE_CATEGORY_CONFIG_MAP, Config, Messages, log
from iris.ui.icons import Icons
from iris.utils import ensure_utc, utc_now


def get_category_specs() -> dict[str, tuple[str, str, str]]:
    """Return localized (icon, label, unit_suffix) metadata per Spotlight category."""
    return {
        "spotify": (str(Icons.SPOTIFY), Messages.CAT_SPOTIFY, Messages.VIS_MIN_SUFFIX),
        "gamer_total": (str(Icons.GAMER), Messages.CAT_GAMER_TOTAL, Messages.VIS_MIN_SUFFIX),
        "gamer_variety": (str(Icons.VARIETY), Messages.CAT_GAMER_VARIETY, f" {Messages.ELITE_UNIT_GAMES}"),
        "streamer": (str(Icons.STREAMER), Messages.CAT_STREAMER, Messages.VIS_MIN_SUFFIX),
        "media": (str(Icons.MEME), Messages.CAT_MEME, f" {Messages.ELITE_UNIT_MEDIA}"),
    }


def format_metric_value(cat_id: str, value: float | int) -> str:
    """Format a weekly Spotlight metric value with its localized unit."""
    specs = get_category_specs()
    if cat_id not in specs:
        raise ValueError(f"Unknown Spotlight category: {cat_id!r}")
    return f"{round(value)}{specs[cat_id][2]}"


def get_category_labels() -> dict[str, str]:
    """Return icon-prefixed localized category labels keyed by category ID."""
    return {cat_id: f"{icon} {label}" for cat_id, (icon, label, _unit) in get_category_specs().items()}


def build_personal_progress_lines(
    main_id: int,
    user_stats: dict,
    elite_data: dict,
) -> list[str]:
    """Build formatted personal progress comparison lines against current weekly leaders."""
    specs = [
        ("spotify", Icons.SPOTIFY, Messages.CAT_SPOTIFY, Messages.VIS_MIN_SUFFIX),
        ("gamer_total", Icons.GAMER, Messages.CAT_GAMER_TOTAL, Messages.VIS_MIN_SUFFIX),
        ("gamer_variety", Icons.VARIETY, Messages.CAT_GAMER_VARIETY, ""),
        ("streamer", Icons.STREAMER, Messages.CAT_STREAMER, Messages.VIS_MIN_SUFFIX),
        ("media", Icons.MEME, Messages.CAT_MEME, ""),
    ]
    lines: list[str] = []
    for cat_id, icon, label, unit in specs:
        cfg_key = ELITE_CATEGORY_CONFIG_MAP.get(cat_id)
        cfg = Config.ELITE_ROLES.get(cfg_key, {}) if cfg_key else {}
        if isinstance(cfg, dict) and cfg.get("enabled", True) is False:
            continue
        my_val = int(user_stats.get(cat_id, 0) or 0)
        leader_entry = elite_data.get(cat_id)
        if leader_entry:
            leader_id, leader_raw, _ = leader_entry
            leader_val = int(leader_raw or 0)
            progress = f"`{my_val}{unit} / {leader_val}{unit}`"
            if leader_id == main_id and leader_val > 0:
                progress += f" — 👑 {Messages.WEEKLY_LEADING_TAG}"
        else:
            progress = f"`{my_val}{unit}`"
        lines.append(f"{icon} **{label}:** {progress}")
    return lines


def _build_elites_nav_row(active_tab: str) -> discord.ui.ActionRow:
    """Build the 2-tab navigation row shared by weekly standings and GOAT log views."""
    row: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
    for tab_id, label in [
        ("weekly", Messages.BTN_ELITES_WEEKLY),
        ("leaderboard", Messages.BTN_ELITES_GOAT),
    ]:
        is_active = active_tab == tab_id
        row.add_item(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary if is_active else discord.ButtonStyle.secondary,
                custom_id=f"elites:{tab_id}",
                disabled=is_active,
            )
        )
    return row


class ModernElitesView(discord.ui.LayoutView):
    """Ephemeral weekly Spotlight standings & personal progress LayoutView."""

    def __init__(
        self,
        guild,
        elite_data,
        personal_lines=None,
        own_wins: int | None = None,
        win_threshold: int | None = None,
        runner_ups: dict[str, tuple[int, float | int]] | None = None,
        role_ids: dict[str, int] | None = None,
        now: datetime.datetime | None = None,
    ):
        super().__init__()
        self.setup_layout(
            guild,
            elite_data,
            personal_lines,
            own_wins,
            win_threshold,
            runner_ups=runner_ups,
            role_ids=role_ids,
            now=now,
        )

    @staticmethod
    def _resolve_badge(guild, cat_id: str, label: str, role_ids: dict[str, int] | None) -> str:
        rid = (role_ids or {}).get(cat_id)
        role = guild.get_role(rid) if rid else None
        if role is None:
            cfg_key = ELITE_CATEGORY_CONFIG_MAP.get(cat_id)
            cfg = Config.ELITE_ROLES.get(cfg_key) if cfg_key else None
            if cfg is not None:
                if not isinstance(cfg, dict):
                    raise TypeError(f"Config.ELITE_ROLES[{cfg_key!r}] must be a dict, got {type(cfg).__name__}")
                cfg_rid = int(cfg.get("role_id") or 0)
                role = guild.get_role(cfg_rid) if cfg_rid else None
                if role is None and cfg.get("name"):
                    role = discord.utils.get(guild.roles, name=cfg["name"])
                    if role is not None:
                        log.warning(
                            f"Spotlight badge fell back to role name '{cfg['name']}' -> {role.id} "
                            f"(cat={cat_id}, guild={getattr(guild, 'id', None)}, role_id={rid or cfg_rid})."
                        )
        if role is not None:
            return f"<@&{role.id}>"
        log.warning(
            f"Spotlight badge could not resolve Discord role for cat={cat_id} "
            f"(guild={getattr(guild, 'id', None)}, role_id={rid}); falling back to label text."
        )
        return f"**{label}**"

    def setup_layout(
        self,
        guild,
        elite_data,
        personal_lines=None,
        own_wins: int | None = None,
        win_threshold: int | None = None,
        runner_ups: dict[str, tuple[int, float | int]] | None = None,
        role_ids: dict[str, int] | None = None,
        now: datetime.datetime | None = None,
    ):
        ref_now = ensure_utc(now) if now is not None else utc_now()
        week_start = (ref_now - datetime.timedelta(days=ref_now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        week_end = week_start + datetime.timedelta(days=7)
        window_line = Messages.WEEKLY_STANDINGS_WINDOW.format(
            start=week_start.strftime("%m.%d."),
            end=(week_end - datetime.timedelta(days=1)).strftime("%m.%d."),
            countdown=f"<t:{int(week_end.timestamp())}:R>",
        )

        container_items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(f"# {Messages.WEEKLY_STANDINGS_TITLE}\n{window_line}"),
            discord.ui.Separator(),
        ]

        specs = get_category_specs()
        winners_list = list(elite_data.items())
        if not winners_list:
            container_items.append(discord.ui.TextDisplay(Messages.ELITE_NO_WEEKLY_DATA))
        else:
            for i, (cat_id, entry) in enumerate(winners_list):
                if cat_id not in specs:
                    raise ValueError(f"Unknown Spotlight category in elite_data: {cat_id!r}")
                if not isinstance(entry, (tuple, list)) or len(entry) < 2:
                    raise ValueError(f"Invalid Spotlight entry for '{cat_id}': expected at least 2 elements, got {entry!r}")
                leader_id, value = entry[0], entry[1]
                member = guild.get_member(leader_id)
                name = member.display_name if member else Messages.LB_UNKNOWN_USER.format(id=leader_id)

                icon, label, _unit = specs[cat_id]
                badge = self._resolve_badge(guild, cat_id, label, role_ids)
                line = f"{icon} {badge} — **{name}** `{format_metric_value(cat_id, value)}`"

                runner = (runner_ups or {}).get(cat_id)
                if runner is not None:
                    runner_id, runner_val = runner
                    r_member = guild.get_member(runner_id)
                    r_name = r_member.display_name if r_member else Messages.LB_UNKNOWN_USER.format(id=runner_id)
                    diff = round(value) - round(runner_val)
                    diff_text = (
                        Messages.WEEKLY_TIE_TAG if diff <= 0 else f"-{format_metric_value(cat_id, diff)}"
                    )
                    runner_text = Messages.WEEKLY_RUNNER_UP.format(
                        name=r_name,
                        value=format_metric_value(cat_id, runner_val),
                        diff=diff_text,
                    )
                    line += f"\n╰ *{runner_text}*"
                container_items.append(discord.ui.TextDisplay(line))

                if i < len(winners_list) - 1:
                    container_items.append(discord.ui.Separator())

        if personal_lines:
            progress_block = list(personal_lines)
            if own_wins is not None and win_threshold:
                if own_wins >= win_threshold:
                    goat_line = f"{Icons.TROPHY} {Messages.ELITE_LOG_GOAT_DONE.format(wins=own_wins)}"
                else:
                    goat_line = f"{Icons.TROPHY} {Messages.ELITE_LOG_GOAT_PROGRESS.format(wins=own_wins, threshold=win_threshold)}"
                progress_block.append(f"**Icon:** {goat_line}")
            container_items.append(discord.ui.Separator())
            container_items.append(
                discord.ui.TextDisplay(f"## {Messages.WEEKLY_YOUR_PROGRESS}\n" + "\n".join(progress_block))
            )

        container_items.append(discord.ui.Separator())
        container_items.append(discord.ui.TextDisplay(f"*{Messages.WEEKLY_STANDINGS_FOOTER}*"))
        container_items.append(discord.ui.Separator())
        container_items.append(_build_elites_nav_row("weekly"))

        self.add_item(discord.ui.Container(*container_items, accent_color=discord.Color(Config.COLOR_PRIMARY)))


class ModernEliteLogView(discord.ui.LayoutView):
    """Sorted Elite Hall of Fame & total wins leaderboard LayoutView."""

    def __init__(self, guild, ranked_users, cat_labels, threshold: int):
        super().__init__()
        container_items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(f"# {Icons.ELITE_LOG} {Messages.REPORT_ELITES_TITLE}"),
            discord.ui.Separator(),
        ]

        if not ranked_users:
            container_items.append(discord.ui.TextDisplay(Messages.REPORT_ELITES_EMPTY))
        else:
            for i, (uid, categories) in enumerate(ranked_users, 1):
                member = guild.get_member(uid)
                name = member.display_name if member else Messages.LB_UNKNOWN_USER.format(id=uid)
                total_wins = sum(categories.values())
                medal = {1: str(Icons.MEDAL_1), 2: str(Icons.MEDAL_2), 3: str(Icons.MEDAL_3)}.get(i, f"**{i:02d}.**")

                if total_wins >= threshold:
                    goat_status = f"{Icons.TROPHY} {Messages.ELITE_LOG_GOAT_DONE.format(wins=total_wins)}"
                else:
                    goat_status = Messages.ELITE_LOG_GOAT_PROGRESS.format(wins=total_wins, threshold=threshold)

                summary = " | ".join(f"{cat_labels.get(cat, cat)}: **{wins}x**" for cat, wins in categories.items())
                container_items.append(discord.ui.TextDisplay(f"{medal} **{name}** — `{goat_status}`\n╰ {summary}"))
                if i < len(ranked_users):
                    container_items.append(discord.ui.Separator())

        container_items.append(discord.ui.Separator())
        container_items.append(
            discord.ui.TextDisplay(f"*{Messages.ELITE_LOG_FOOTER.format(threshold=threshold)}*")
        )
        container_items.append(discord.ui.Separator())
        container_items.append(_build_elites_nav_row("leaderboard"))
        self.add_item(discord.ui.Container(*container_items, accent_color=discord.Color(0xFFD700)))

