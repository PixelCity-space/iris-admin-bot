import discord

from iris.config import Config, Messages
from iris.ui.icons import Icons
from iris.utils import utc_now


class ModernLeaderboardView(discord.ui.LayoutView):
    """Builds the interactive ephemeral Top 10 leaderboard LayoutView."""

    def __init__(self, items, timeframe, guild):
        super().__init__()
        self.guild = guild
        self.timeframe = timeframe
        self.setup_layout(items)

    def setup_layout(self, items):
        title_text = Messages.get_lb_title(self.timeframe)
        container_items: list[discord.ui.Item] = [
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
        container_items: list[discord.ui.Item] = [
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

