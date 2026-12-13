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
        key = (member.guild.id, member.id)
        last = self._recent_boosts.get(key)
        if last is not None and (now - last) < 15.0:
            log.debug(f"Deduped duplicate boost event for {member.display_name} ({member.id}) in {member.guild.name}")
            return
        self._recent_boosts[key] = now
        log.info(f"Boost detected: {member.display_name} ({member.id}) in {member.guild.name}")
        await self.handle_boost(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.bot:
            return
        if before.premium_since is None and after.premium_since is not None:
            await self._send_deduped_boost(after)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or not isinstance(message.author, discord.Member) or message.author.bot:
            return
        if message.type in _BOOST_MSG_TYPES:
            await self._send_deduped_boost(message.author)

    async def handle_boost(self, member: discord.Member):
        session = getattr(self.bot, "http_session", None)
        try:
            await NotificationService.send_notification(member, Config.BOOST, session=session)
        except Exception as e:
            log.error(f"Error handling boost notification for {member.id} in {member.guild.name}: {e}", exc_info=True)


async def setup(bot):
    await bot.add_cog(BoostCog(bot))
