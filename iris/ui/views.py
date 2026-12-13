import datetime

import discord

from iris.config import ELITE_CATEGORY_CONFIG_MAP, Config, Messages
from iris.ui.icons import Icons
from iris.ui.spotlight import format_metric_value, get_category_specs
from iris.utils import ensure_utc, utc_now


class ModernLeaderboardView(discord.ui.LayoutView):
    """Builds the interactive ephemeral Top 10 leaderboard LayoutView."""

    def __init__(self, items, timeframe, guild):
        super().__init__()
        self.guild = guild
        self.timeframe = timeframe
        self.setup_layout(items)

    def setup_layout(self, items):
        title_text = Messages.get_lb_title(self.timeframe)
        container_items = [
            discord.ui.TextDisplay(f"# {title_text}"),
            discord.ui.Separator(),
        ]

        if not items:
            container_items.append(discord.ui.TextDisplay(Messages.LB_EMPTY))
        else:
            for i, entry in enumerate(items, 1):
                m = self.guild.get_member(entry.user_id)
                name = m.mention if m else Messages.LB_UNKNOWN_USER.format(id=entry.user_id)

                medal = {1: str(Icons.MEDAL_1), 2: str(Icons.MEDAL_2), 3: str(Icons.MEDAL_3)}.get(i, f"**{i:02d}.**")
                details = Messages.LB_ENTRY_STATS.format(
                    msg=entry.messages,
                    reac=entry.reactions,
                    voice=int(entry.voice_minutes),
                    media=entry.media_count,
                    stream=int(entry.stream_minutes),
                    unit=Messages.VIS_MIN_SUFFIX,
                )
                info = f"{medal} {name} - **{entry.points:,.2f} {Messages.LB_POINTS}**\n╰ `{details}`"
                container_items.append(discord.ui.TextDisplay(info))

                if i < len(items):
                    container_items.append(discord.ui.Separator())

        container_items.append(discord.ui.Separator())
        container_items.append(discord.ui.TextDisplay(Messages.LB_FOOTER_POINTS))

        row = discord.ui.ActionRow()
        for tf, label in [
            ("weekly", Messages.BTN_WEEKLY),
            ("monthly", Messages.BTN_MONTHLY),
            ("alltime", Messages.BTN_ALLTIME),
        ]:
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=f"top:{self.timeframe}:{tf}")
            if tf == self.timeframe:
                btn.style = discord.ButtonStyle.primary
                btn.disabled = True
            row.add_item(btn)

        row.add_item(discord.ui.Button(label=Messages.BTN_MY_RANK, style=discord.ButtonStyle.secondary, custom_id=f"top:{self.timeframe}:show_me"))
        container_items.append(row)

        self.add_item(discord.ui.Container(*container_items, accent_color=discord.Color(Config.COLOR_PRIMARY)))


class ModernProfileView(discord.ui.LayoutView):
    """Builds the interactive ephemeral user profile card LayoutView."""

    def __init__(
        self,
        profile,
        social,
        partners,
        top_games,
        avg_daily,
        avg_voice,
        joined_at=None,
        tenure_days=0,
        efficiency=0,
        chart_url=None,
        timeframe="me",
    ):
        super().__init__()
        self.timeframe = timeframe
        user = profile.user
        rank_label = (
            f"#{profile.rank}. {Messages.PROFILE_RANK}"
            if profile.rank is not None
            else Messages.PROFILE_UNRANKED
        )
        container_items = [
            discord.ui.Section(
                f"# {user.display_name} • {rank_label}\n{Messages.PROFILE_SUBTITLE}",
                accessory=discord.ui.Thumbnail(user.display_avatar.url),
            ),
            discord.ui.Separator(),
        ]

        stats_text = (
            Messages.STAT_TOTAL_SCORE.format(points=f"{profile.points:,.2f}")
            + "\n"
            + Messages.STAT_DETAILS.format(
                msg=profile.message_count,
                reac=profile.reaction_count,
                media=profile.media_count,
                voice=int(profile.voice_minutes),
                stream=int(profile.stream_minutes),
            )
            + "\n"
        )
        if profile.spotify_minutes > 0:
            stats_text += Messages.STAT_SPOTIFY.format(spotify=int(profile.spotify_minutes)) + "\n"

        container_items.append(discord.ui.TextDisplay(Messages.SECTION_ACTIVITY + "\n" + stats_text))

        last_active = profile.last_active or utc_now()
        last_active_str = last_active.strftime("%Y-%m-%d %H:%M")
        timing_text = (
            Messages.STAT_LAST_ACTIVE.format(time=last_active_str)
            + "\n"
            + Messages.STAT_DAILY_AVG.format(avg=avg_daily)
            + "\n"
            + Messages.STAT_AVG_VOICE.format(avg=avg_voice)
        )
        container_items.append(discord.ui.TextDisplay(Messages.SECTION_STATS + "\n" + timing_text))

        social_lines = []
        top_channel = social.get("top_channel") if social else None
        if top_channel:
            social_lines.append(Messages.SOCIAL_FAV_ROOM.format(id=top_channel))
        if social and social.get("top_emoji"):
            social_lines.append(Messages.SOCIAL_FAV_EMOJI.format(emoji=social["top_emoji"]))
        if partners:
            for pid, _ in partners[:1]:
                social_lines.append(Messages.SOCIAL_BEST_FRIEND.format(id=pid))

        if social_lines:
            container_items.append(discord.ui.TextDisplay(Messages.SECTION_COMMUNITY + "\n" + "\n".join(social_lines)))

        if joined_at:
            join_str = joined_at.strftime("%Y-%m-%d")
            vet_text = (
                Messages.STAT_JOIN_DATE.format(date=join_str)
                + "\n"
                + Messages.STAT_TENURE.format(days=tenure_days)
                + "\n"
                + Messages.STAT_LOYALTY.format(efficiency=f"{efficiency:.2f}")
            )
            container_items.append(discord.ui.TextDisplay(Messages.SECTION_VETERAN + "\n" + vet_text))

        if top_games:
            games_text = " | ".join([f"`{g[0].replace(Config.GAME_ROLE_PREFIX, '')}` ({int(g[1] or 0)}p)" for g in top_games])
            container_items.append(discord.ui.TextDisplay(Messages.SECTION_GAMES + "\n" + games_text))

        if chart_url:
            container_items.append(discord.ui.Separator())
            container_items.append(discord.ui.TextDisplay(Messages.SECTION_ACTIVITY_7D))
            mg = discord.ui.MediaGallery()
            mg.add_item(media=chart_url)
            container_items.append(mg)

        container_items.append(discord.ui.Separator())
        row = discord.ui.ActionRow()
        for tf, label in [
            ("weekly", Messages.BTN_WEEKLY),
            ("monthly", Messages.BTN_MONTHLY),
            ("alltime", Messages.BTN_ALLTIME),
        ]:
            row.add_item(discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=f"top:{self.timeframe}:{tf}"))

        row.add_item(discord.ui.Button(label=Messages.BTN_MY_RANK, style=discord.ButtonStyle.primary, custom_id=f"top:{self.timeframe}:show_me", disabled=True))
        container_items.append(row)

        self.add_item(discord.ui.Container(*container_items, accent_color=discord.Color(Config.COLOR_PRIMARY)))


def _build_elites_nav_row(active_tab: str) -> discord.ui.ActionRow:
    """Build the 2-tab navigation row shared by weekly standings and GOAT log views."""
    row = discord.ui.ActionRow()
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
            cfg = Config.ELITE_ROLES.get(cfg_key, {}) if cfg_key else {}
            if isinstance(cfg, dict):
                cfg_rid = int(cfg.get("role_id") or 0)
                role = guild.get_role(cfg_rid) if cfg_rid else None
                if role is None and cfg.get("name"):
                    role = discord.utils.get(guild.roles, name=cfg["name"])
        return f"<@&{role.id}>" if role is not None else f"**{label}**"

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
        ref_now = ensure_utc(now) if now else utc_now()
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
                leader_id, value, msg_template = entry
                member = guild.get_member(leader_id)
                name = member.display_name if member else Messages.LB_UNKNOWN_USER.format(id=leader_id)

                if cat_id in specs:
                    icon, label, _unit = specs[cat_id]
                    badge = self._resolve_badge(guild, cat_id, label, role_ids)
                    line = f"{icon} {badge} — **{name}** `{format_metric_value(cat_id, value)}`"

                    runner = (runner_ups or {}).get(cat_id)
                    if runner is not None:
                        runner_id, runner_val = runner
                        r_member = guild.get_member(runner_id)
                        r_name = r_member.display_name if r_member else Messages.LB_UNKNOWN_USER.format(id=runner_id)
                        diff = int(round(value)) - int(round(runner_val))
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
                else:
                    container_items.append(discord.ui.TextDisplay(f"### {msg_template.format(name=name, value=value)}"))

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

