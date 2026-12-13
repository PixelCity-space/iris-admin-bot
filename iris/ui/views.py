import discord
from discord.ui import TextInput

from iris.config import Config, Messages, get_feedback, log, t
from iris.ui.icons import Icons
from iris.utils import utc_now


class ModernLeaderboardView(discord.ui.LayoutView):
    """Builds the interactive Top 10 leaderboard LayoutView."""

    def __init__(self, items, timeframe, guild, user_data=None, show_user=False, static=False, shared_by=None):
        super().__init__()
        self.guild = guild
        self.timeframe = timeframe
        self.user_data = user_data
        self.show_user = show_user
        self.static = static
        self.shared_by = shared_by
        self.setup_layout(items)

    def setup_layout(self, items):
        title_text = Messages.get_lb_title(self.timeframe)
        container_items = []

        if self.shared_by:
            container_items.append(discord.ui.TextDisplay(Messages.LB_SHARED_BY.format(user=self.shared_by)))
            container_items.append(discord.ui.Separator())

        container_items.append(discord.ui.TextDisplay(f"# {title_text}"))
        container_items.append(discord.ui.Separator())

        if not items:
            container_items.append(discord.ui.TextDisplay(Messages.LB_EMPTY))
        else:
            for i, entry in enumerate(items, 1):
                m = self.guild.get_member(entry.user_id)
                if self.static:
                    name = f"**{m.display_name}**" if m else Messages.LB_UNKNOWN_USER.format(id=entry.user_id)
                else:
                    name = m.mention if m else Messages.LB_UNKNOWN_USER.format(id=entry.user_id)

                medal = {1: str(Icons.MEDAL_1), 2: str(Icons.MEDAL_2), 3: str(Icons.MEDAL_3)}.get(i, f"**{i:02d}.**")
                info = (
                    f"{medal} {name} - **{entry.points:,.2f} {Messages.LB_POINTS}**\n"
                    f"╰ `M: {entry.messages} | R: {entry.reactions} | V: {int(entry.voice_minutes)}p | "
                    f"Me: {entry.media_count} | S: {int(entry.stream_minutes)}p`"
                )
                container_items.append(discord.ui.TextDisplay(info))

                if i < len(items):
                    container_items.append(discord.ui.Separator())

        container_items.append(discord.ui.Separator())
        container_items.append(discord.ui.TextDisplay(Messages.LB_FOOTER_POINTS))

        if not self.static:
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
            row.add_item(discord.ui.Button(label=Messages.BTN_SHARE, style=discord.ButtonStyle.success, custom_id=f"top:{self.timeframe}:share"))
            container_items.append(row)

        self.add_item(discord.ui.Container(*container_items, accent_color=discord.Color(Config.COLOR_PRIMARY)))


class ModernProfileView(discord.ui.LayoutView):
    """Builds the user's statistics profile card LayoutView."""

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
        static=False,
        shared_by=None,
    ):
        super().__init__()
        self.timeframe = timeframe
        self.static = static
        self.shared_by = shared_by
        user = profile.user
        container_items = []

        if self.shared_by:
            container_items.append(discord.ui.TextDisplay(Messages.PROFILE_SHARED_BY.format(user=self.shared_by)))
            container_items.append(discord.ui.Separator())

        container_items.append(
            discord.ui.Section(
                f"# {user.display_name} • #{profile.rank}. {Messages.PROFILE_RANK}\n{Messages.PROFILE_SUBTITLE}",
                accessory=discord.ui.Thumbnail(user.display_avatar.url),
            )
        )
        container_items.append(discord.ui.Separator())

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
            ch = user.guild.get_channel(top_channel)
            name = f"#{ch.name}" if ch else f"#{top_channel}"
            if self.static:
                social_lines.append(Messages.SOCIAL_FAV_ROOM_STATIC.format(name=name))
            else:
                social_lines.append(Messages.SOCIAL_FAV_ROOM.format(id=top_channel))
        if social and social.get("top_emoji"):
            social_lines.append(Messages.SOCIAL_FAV_EMOJI.format(emoji=social["top_emoji"]))
        if partners:
            for pid, _ in partners[:1]:
                p = user.guild.get_member(pid)
                name = f"**{p.display_name}**" if p else f"**{pid}**"
                if self.static:
                    social_lines.append(Messages.SOCIAL_BEST_FRIEND_STATIC.format(name=name))
                else:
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
            container_items.append(discord.ui.TextDisplay(f"{Messages.SECTION_ACTIVITY} (7D)"))
            mg = discord.ui.MediaGallery()
            mg.add_item(media=chart_url)
            container_items.append(mg)

        if not self.static:
            container_items.append(discord.ui.Separator())
            row = discord.ui.ActionRow()
            for tf, label in [
                ("weekly", Messages.BTN_WEEKLY),
                ("monthly", Messages.BTN_MONTHLY),
                ("alltime", Messages.BTN_ALLTIME),
            ]:
                row.add_item(discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=f"top:{self.timeframe}:{tf}"))

            row.add_item(discord.ui.Button(label=Messages.BTN_MY_RANK, style=discord.ButtonStyle.primary, custom_id=f"top:{self.timeframe}:show_me", disabled=True))
            row.add_item(discord.ui.Button(label=Messages.BTN_SHARE, style=discord.ButtonStyle.success, custom_id=f"top:{self.timeframe}:share"))
            container_items.append(row)

        self.add_item(discord.ui.Container(*container_items, accent_color=discord.Color(Config.COLOR_PRIMARY)))


class ModernElitesView(discord.ui.LayoutView):
    """Weekly Elite standings/announcement LayoutView."""

    def __init__(self, guild, elite_data, hof_notices=None, title=None, footer=None):
        super().__init__()
        try:
            self.setup_layout(guild, elite_data, hof_notices, title, footer)
        except Exception as e:
            log.error(f"Error in ModernElitesView init: {e}", exc_info=True)

    def setup_layout(self, guild, elite_data, hof_notices, title, footer):
        container_items = []

        title = title or Messages.ELITES_TITLE
        container_items.append(discord.ui.TextDisplay(f"# {title}\n{utc_now().strftime('%Y-%m-%d')}"))
        container_items.append(discord.ui.Separator())

        winners_list = list(elite_data.items())
        for i, (_cat_id, (leader_id, value, msg_template)) in enumerate(winners_list):
            member = guild.get_member(leader_id)
            name = member.display_name if member else f"Ismeretlen ({leader_id})"
            container_items.append(discord.ui.TextDisplay(f"### {msg_template.format(name=name, value=value)}"))
            if i < len(winners_list) - 1:
                container_items.append(discord.ui.Separator())

        if hof_notices:
            container_items.append(discord.ui.Separator())
            container_items.append(discord.ui.TextDisplay(f"## {Messages.ELITE_HALL_OF_FAME_TITLE}\n" + "\n".join(hof_notices)))

        footer = footer or Messages.ELITES_FOOTER
        container_items.append(discord.ui.Separator())
        container_items.append(discord.ui.TextDisplay(f"*{footer}*"))

        self.add_item(discord.ui.Container(*container_items, accent_color=discord.Color(Config.COLOR_PRIMARY)))


class AltAccountModal(discord.ui.Modal):
    """Modal for linking an alt Discord account to a main account."""

    def __init__(self):
        super().__init__(title=t("MODAL_ALT_TITLE"))

        self.alt_id = TextInput(
            label=t("MODAL_ALT_LABEL"),
            placeholder=t("MODAL_ALT_PLACEHOLDER"),
            min_length=17,
            max_length=20,
            required=True,
        )
        self.main_id = TextInput(
            label=t("MODAL_MAIN_LABEL"),
            placeholder=t("MODAL_MAIN_PLACEHOLDER"),
            min_length=17,
            max_length=20,
            required=True,
        )

        self.add_item(self.alt_id)
        self.add_item(self.main_id)

    async def on_submit(self, interaction: discord.Interaction):
        if not self.alt_id.value.isdigit() or not self.main_id.value.isdigit():
            await interaction.response.send_message(get_feedback("ERR_INVALID_ID"), ephemeral=True)
            return

        alt_id_int = int(self.alt_id.value)
        main_id_int = int(self.main_id.value)

        if Config.update_user_mapping(alt_id_int, main_id_int):
            await interaction.response.send_message(
                get_feedback("MODAL_ALT_SUCCESS", alt_id=alt_id_int, main_id=main_id_int),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(get_feedback("ERR_CONFIG_SAVE"), ephemeral=True)

