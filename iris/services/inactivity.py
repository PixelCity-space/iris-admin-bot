"""Inactivity stage role transitions and Basic Member role award logic."""

import asyncio
from collections import OrderedDict

import discord

from iris.config import Config, log
from iris.discord.members import get_linked_accounts
from iris.discord.role_sync import ensure_guild_role
from iris.utils import ensure_utc, parse_color, utc_now

_STAGE2_CACHE_MAX = 5000
_ROLE_SYNC_SPECS = (
    ("stage_1", "STAGE_1_ROLE_ID"),
    ("stage_2", "STAGE_2_ROLE_ID"),
    ("basic_member", "BASIC_MEMBER_ROLE_ID"),
)


class InactivityService:
    """Manages Stage 1/2 inactivity roles and Basic Member role awards across linked accounts."""

    def __init__(self, bot):
        self.bot = bot
        self._stage2_returned_at: OrderedDict[tuple[int, int], object] = OrderedDict()
        self._warned_missing_stage1: set[int] = set()

    def _cache_stage2_returned_at(self, key: tuple[int, int], value: object) -> None:
        self._stage2_returned_at[key] = value
        self._stage2_returned_at.move_to_end(key)
        while len(self._stage2_returned_at) > _STAGE2_CACHE_MAX:
            self._stage2_returned_at.popitem(last=False)

    @property
    def db(self):
        return self.bot.db

    async def sync_managed_roles(self, guild: discord.Guild) -> None:
        """Non-destructively sync stage_1/stage_2/basic_member roles (edit/create only, never delete)."""
        role_sync = getattr(Config, "ROLE_SYNC", {})
        if not isinstance(role_sync, dict) or not role_sync:
            return

        roles_by_name = {r.name: r for r in guild.roles}
        updates: dict[str, int] = {}

        for key, attr_name in _ROLE_SYNC_SPECS:
            spec = role_sync.get(key)
            if not isinstance(spec, dict) or spec.get("enabled", True) is False:
                continue
            name = spec.get("name")
            if not name:
                continue

            has_color = "color" in spec and spec["color"] is not None
            color_int = parse_color(spec.get("color"), default=0x99AAB5) if has_color else None
            cfg_role_id = int(getattr(Config, attr_name, 0) or 0)

            role = await ensure_guild_role(
                guild,
                roles_by_name,
                name=name,
                color_int=color_int,
                cfg_role_id=cfg_role_id,
                edit_reason="Syncing managed role with config/bot.json",
                create_reason="Automated System Role Setup",
                role_label="system role",
            )
            if role is None:
                continue

            if cfg_role_id != role.id:
                setattr(Config, attr_name, role.id)
                updates[key] = role.id

        if updates:
            if Config.update_bot_role_ids(updates):
                log.info("Updated config/bot.json with synced system role IDs.")
            else:
                log.error("Failed to persist system role IDs to config/bot.json.")

    async def update_stage_roles(self, member: discord.Member, main_id: int) -> None:
        stage1_role = member.guild.get_role(Config.STAGE_1_ROLE_ID)
        stage2_role = member.guild.get_role(Config.STAGE_2_ROLE_ID)
        if not stage1_role and not stage2_role:
            return

        all_linked = get_linked_accounts(member.guild, main_id, member)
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
                self._cache_stage2_returned_at(cache_key, returned_at)
        now = utc_now()

        for m in all_linked:
            if stage1_role and stage1_role in m.roles:
                try:
                    role_ops = [m.remove_roles(stage1_role)]
                    if stage2_role and stage2_role not in m.roles:
                        role_ops.append(m.add_roles(stage2_role))
                    await asyncio.gather(*role_ops)
                    await self.db.activity.set_returned_at(main_id, member.guild.id, now)
                    self._cache_stage2_returned_at(cache_key, now)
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
            for m in get_linked_accounts(member.guild, main_id, member)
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
                await self.db.history.log_role(main_id, member.guild.id, role.name, action="ADDED")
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
                if guild.id not in self._warned_missing_stage1:
                    self._warned_missing_stage1.add(guild.id)
                    log.warning(
                        f"Inactivity check skipped for {guild.name} ({guild.id}): Stage 1 role {Config.STAGE_1_ROLE_ID} not found."
                    )
                continue
            self._warned_missing_stage1.discard(guild.id)

            data = await self.db.activity.get_inactive_users(guild.id, Config.STAGE_1_DAYS)
            sem = asyncio.Semaphore(5)
            uids_to_clear: set[int] = set()

            async def _process_member_inactivity(uid: int, d: dict, m: discord.Member) -> None:
                inactive_days = (now - ensure_utc(d["last_active"])).days
                async with sem:
                    if inactive_days >= Config.STAGE_1_DAYS:
                        if r1 not in m.roles:
                            try:
                                role_ops = [m.add_roles(r1)]
                                if r2 and r2 in m.roles:
                                    role_ops.append(m.remove_roles(r2))
                                await asyncio.gather(*role_ops)
                                uids_to_clear.add(uid)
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
                                uids_to_clear.add(uid)
                                self._stage2_returned_at.pop((guild.id, uid), None)

            coros = []
            for uid, d in data.items():
                if Config.get_main_id(uid) != uid:
                    continue
                for m in get_linked_accounts(guild, uid):
                    coros.append(_process_member_inactivity(uid, d, m))
            if coros:
                await asyncio.gather(*coros)
            if uids_to_clear:
                await self.db.activity.clear_returned_at_batch(guild.id, list(uids_to_clear))
