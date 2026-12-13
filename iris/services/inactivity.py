"""Inactivity stage role transitions and Basic Member role award logic."""

import asyncio

import discord

from iris.config import Config, log
from iris.utils import ensure_utc, utc_now


class InactivityService:
    """Manages Stage 1/2 inactivity roles and Basic Member role awards across linked accounts."""

    def __init__(self, bot):
        self.bot = bot
        self._stage2_returned_at: dict[tuple[int, int], object] = {}

    @property
    def db(self):
        return self.bot.db

    @staticmethod
    def get_linked_accounts(
        guild: discord.Guild,
        main_id: int,
        member: discord.Member | None = None,
    ) -> list[discord.Member]:
        """Resolve all non-bot guild members linked to main_id in O(1) via guild.get_member."""
        linked_ids = Config.get_linked_user_ids(main_id)
        if len(linked_ids) == 1 and member is not None and member.id == main_id:
            return [member]
        resolved = [m for uid in linked_ids if (m := guild.get_member(uid)) is not None and not m.bot]
        if resolved:
            return resolved
        return [member] if member is not None and not member.bot else []

    async def update_stage_roles(self, member: discord.Member, main_id: int) -> None:
        stage1_role = member.guild.get_role(Config.STAGE_1_ROLE_ID)
        stage2_role = member.guild.get_role(Config.STAGE_2_ROLE_ID)
        if not stage1_role and not stage2_role:
            return

        all_linked = self.get_linked_accounts(member.guild, main_id, member)
        needs_stage2_check = any(stage2_role and stage2_role in m.roles for m in all_linked)
        has_stage1 = any(stage1_role and stage1_role in m.roles for m in all_linked)
        if not has_stage1 and not needs_stage2_check:
            return

        cache_key = (member.guild.id, main_id)
        returned_at = None
        if needs_stage2_check:
            if cache_key in self._stage2_returned_at:
                returned_at = self._stage2_returned_at[cache_key]
            else:
                data = await self.db.activity.get_user_data(main_id, member.guild.id)
                returned_at = data.get("returned_at") if data else None
                self._stage2_returned_at[cache_key] = returned_at
        now = utc_now()

        for m in all_linked:
            if stage1_role and stage1_role in m.roles:
                try:
                    role_ops = [m.remove_roles(stage1_role)]
                    if stage2_role and stage2_role not in m.roles:
                        role_ops.append(m.add_roles(stage2_role))
                    await asyncio.gather(*role_ops)
                    await self.db.activity.set_returned_at(main_id, member.guild.id, now)
                    self._stage2_returned_at[cache_key] = now
                except discord.Forbidden:
                    log.warning(f"Forbidden: Could not toggle Stage 1/2 roles for {m.display_name} in {member.guild.name}.")
            elif stage2_role and stage2_role in m.roles and returned_at:
                delta = now - ensure_utc(returned_at)
                if 60 <= delta.total_seconds() <= (Config.STAGE_2_GRACE_DAYS * 24 * 3600):
                    try:
                        await m.remove_roles(stage2_role)
                        await self.db.activity.set_returned_at(main_id, member.guild.id, None)
                        self._stage2_returned_at.pop(cache_key, None)
                    except discord.Forbidden:
                        log.warning(f"Forbidden: Could not remove Stage 2 role from {m.display_name} in {member.guild.name}.")

    async def check_basic_member_award(self, member: discord.Member) -> None:
        if Config.BASIC_MEMBER_THRESHOLD_MINS == 0:
            return

        role = member.guild.get_role(Config.BASIC_MEMBER_ROLE_ID)
        if not role:
            return

        main_id = Config.get_main_id(member.id)
        excluded_set = set(Config.BASIC_MEMBER_EXCLUDED_ROLES)
        eligible = [
            m
            for m in self.get_linked_accounts(member.guild, main_id, member)
            if role not in m.roles and not any(r.id in excluded_set for r in m.roles)
        ]
        if not eligible:
            return

        current_data = await self.db.activity.get_user_data(main_id, member.guild.id)
        if not current_data:
            return

        qual_mins = current_data.get("qualified_voice_minutes", 0)
        if qual_mins < Config.BASIC_MEMBER_THRESHOLD_MINS:
            return

        for m in eligible:
            try:
                await m.add_roles(role)
                log.info(f"Awarded Basic Member role to {m.display_name} ({m.id}) - Qualified: {int(qual_mins)} mins")
                await self.db.activity.log_role(main_id, member.guild.id, role.name, action="ADDED")
            except discord.Forbidden:
                log.warning(
                    f"Forbidden: Could not award Basic Member role '{role.name}' to {m.display_name} ({m.id}) in {member.guild.name}."
                )

    async def run_inactivity_check(self, guilds) -> None:
        now = utc_now()
        for guild in guilds:
            r1 = guild.get_role(Config.STAGE_1_ROLE_ID)
            r2 = guild.get_role(Config.STAGE_2_ROLE_ID)
            if not r1:
                continue

            data = await self.db.activity.get_inactive_users(guild.id, Config.STAGE_1_DAYS)
            sem = asyncio.Semaphore(5)

            async def _process_member_inactivity(uid: int, d: dict, m: discord.Member) -> None:
                inactive_days = (now - ensure_utc(d["last_active"])).days
                async with sem:
                    if inactive_days >= Config.STAGE_1_DAYS:
                        if r1 not in m.roles:
                            try:
                                await m.add_roles(r1)
                                if r2 and r2 in m.roles:
                                    await m.remove_roles(r2)
                                await self.db.activity.set_returned_at(uid, guild.id, None)
                                self._stage2_returned_at.pop((guild.id, uid), None)
                                log.info(
                                    f"Inactivity check: Assigned Stage 1 role '{r1.name}' to {m.display_name} ({inactive_days}d inactive) in {guild.name}."
                                )
                            except discord.Forbidden:
                                log.warning(
                                    f"Forbidden: Could not assign Stage 1 role '{r1.name}' to {m.display_name} ({m.id}) in {guild.name}."
                                )
                    elif d["returned_at"]:
                        if (now - ensure_utc(d["returned_at"])).days >= Config.STAGE_2_GRACE_DAYS:
                            removed = True
                            if r2 and r2 in m.roles:
                                try:
                                    await m.remove_roles(r2)
                                    log.info(
                                        f"Inactivity check: Removed expired Stage 2 role '{r2.name}' from {m.display_name} in {guild.name}."
                                    )
                                except discord.Forbidden:
                                    removed = False
                                    log.warning(
                                        f"Forbidden: Could not remove Stage 2 role '{r2.name}' from {m.display_name} ({m.id}) in {guild.name}."
                                    )
                            if removed:
                                await self.db.activity.set_returned_at(uid, guild.id, None)
                                self._stage2_returned_at.pop((guild.id, uid), None)

            coros = []
            for uid, d in data.items():
                if Config.get_main_id(uid) != uid:
                    continue
                for m in self.get_linked_accounts(guild, uid):
                    coros.append(_process_member_inactivity(uid, d, m))
            if coros:
                await asyncio.gather(*coros)
