import time

import discord
from discord.ext import commands

from iris.config import Config, log
from iris.services.notifications import NotificationService

_BOOST_MSG_TYPES = {
    discord.MessageType.premium_guild_subscription,
    discord.MessageType.premium_guild_tier_1,
    discord.MessageType.premium_guild_tier_2,
    discord.MessageType.premium_guild_tier_3,
}


class BoostCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._recent_boosts: dict[tuple[int, int], float] = {}

    async def _send_deduped_boost(self, member: discord.Member) -> None:
        now = time.monotonic()
        stale = [k for k, ts in self._recent_boosts.items() if (now - ts) >= 15.0]
        for k in stale:
            self._recent_boosts.pop(k, None)

        key = (member.guild.id, member.id)
        if key in self._recent_boosts:
            log.debug(f"Deduped duplicate boost event for {member.display_name} ({member.id}) in {member.guild.name}")
            return
        self._recent_boosts[key] = now
        log.info(f"Boost detected: {member.display_name} ({member.id}) in {member.guild.name}")
        await self.handle_boost(member)

    @staticmethod
    async def _resolve_guild_member(message: discord.Message) -> discord.Member | None:
        guild = message.guild
        if guild is None:
            return None
        author = message.author
        if isinstance(author, discord.Member):
            return author
        member = guild.get_member(author.id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(author.id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            log.warning(
                f"Could not resolve boost message author {author.id} in {guild.name} ({guild.id}) "
                f"(msg={message.id}): {e}"
            )
            return None

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.bot:
            return
        if before.premium_since is None and after.premium_since is not None:
            await self._send_deduped_boost(after)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or getattr(message.author, "bot", False):
            return
        if message.type not in _BOOST_MSG_TYPES:
            return
        member = await self._resolve_guild_member(message)
        if member is None:
            log.debug(f"Ignored boost system message {message.id} in {message.guild.name}: member could not be resolved.")
            return
        if member.bot:
            return
        await self._send_deduped_boost(member)

    async def handle_boost(self, member: discord.Member):
        if not Config.BOOST.get("enabled", False):
            log.debug(
                f"Boost notification skipped for {member.id} in {member.guild.name} ({member.guild.id}): "
                f"boost notifications disabled."
            )
            return
        session = getattr(self.bot, "http_session", None)
        try:
            await NotificationService.send_notification(member, Config.BOOST, session=session)
        except Exception as e:
            log.error(
                f"Error handling boost notification for {member.id} in {member.guild.name} ({member.guild.id}): {e}",
                exc_info=True,
            )


async def setup(bot):
    await bot.add_cog(BoostCog(bot))
