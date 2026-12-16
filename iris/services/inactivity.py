"""Inactivity stage role transitions and Basic Member role award logic."""

import asyncio
import datetime
from collections import OrderedDict

import discord

from iris.config import Config, log
from iris.discord.members import get_linked_accounts
from iris.discord.role_sync import safe_edit_member_roles
from iris.utils import ensure_utc, utc_now

_STAGE2_CACHE_MAX = 5000


class InactivityService:
    """Manages Stage 1/2 inactivity roles and Basic Member role awards across linked accounts."""

    def __init__(self, bot):
        self.bot = bot
        self._stage2_returned_at: OrderedDict[tuple[int, int], datetime.datetime | None] = OrderedDict()
        self._warned_missing_stage1: set[int] = set()
        self._warned_missing_basic: set[int] = set()

    def _cache_stage2_returned_at(self, key: tuple[int, int], value: datetime.datetime | None) -> None:
        self._stage2_returned_at[key] = value
        self._stage2_returned_at.move_to_end(key)
        while len(self._stage2_returned_at) > _STAGE2_CACHE_MAX:
            self._stage2_returned_at.popitem(last=False)

    @property
    def db(self):
        return self.bot.db

    async def update_stage_roles(self, member: discord.Member, main_id: int) -> None:
        stage1_role = member.guild.get_role(Config.STAGE_1_ROLE_ID)
        stage2_role = member.guild.get_role(Config.STAGE_2_ROLE_ID)
        if not stage1_role and not stage2_role:
            log.debug(
                f"Stage role sync skipped in {member.guild.name} ({member.guild.id}): neither Stage 1 ({Config.STAGE_1_ROLE_ID}) "
                f"nor Stage 2 ({Config.STAGE_2_ROLE_ID}) role found."
            )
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
                returned_at = await self.db.activity.get_returned_at(main_id, member.guild.id)
                self._cache_stage2_returned_at(cache_key, returned_at)
        now = utc_now()
        set_returned_now = False
        cleared_returned = False

        async def _sync_member_stage(m: discord.Member) -> tuple[bool, bool]:
            if stage1_role and stage1_role in m.roles:
                add_roles = (stage2_role,) if (stage2_role and stage2_role not in m.roles) else ()
                if await safe_edit_member_roles(
                    m, add=add_roles, remove=(stage1_role,), role_label="Stage 1/2 roles"
                ):
                    return True, False
            elif stage2_role and stage2_role in m.roles:
                if returned_at is None:
                    log.debug(
                        f"Stage 2 role present for main={main_id} in {member.guild.name} ({member.guild.id}), "
                        f"but returned_at is None; skipping grace check."
                    )
                else:
                    delta = now - ensure_utc(returned_at)
                    secs = delta.total_seconds()
                    if 60 <= secs <= (Config.STAGE_2_GRACE_DAYS * 24 * 3600):
                        if await safe_edit_member_roles(m, remove=(stage2_role,), role_label="Stage 2 role"):
                            return False, True
                    elif secs < 60:
                        log.debug(
                            f"Stage 2 grace kept for main={main_id} in {member.guild.name} ({member.guild.id}): "
                            f"{secs:.1f}s elapsed (< 60s buffer)."
                        )
                    else:
                        log.debug(
                            f"Stage 2 grace expired for main={main_id} in {member.guild.name} ({member.guild.id}) "
                            f"({secs / 86400:.1f}d > {Config.STAGE_2_GRACE_DAYS}d); awaiting scheduled sweep."
                        )
            return False, False

        if len(all_linked) == 1:
            set_returned_now, cleared_returned = await _sync_member_stage(all_linked[0])
        else:
            outcomes = await asyncio.gather(*(_sync_member_stage(m) for m in all_linked))
            set_returned_now = any(s for s, _c in outcomes)
            cleared_returned = any(c for _s, c in outcomes)

        if set_returned_now:
            await self.db.activity.set_returned_at(main_id, member.guild.id, now)
            self._cache_stage2_returned_at(cache_key, now)
            log.info(
                f"Inactivity transition: main={main_id} moved Stage 1 -> Stage 2 "
                f"in {member.guild.name} ({member.guild.id})."
            )
        elif cleared_returned:
            await self.db.activity.set_returned_at(main_id, member.guild.id, None)
            self._stage2_returned_at.pop(cache_key, None)
            log.info(
                f"Inactivity transition: main={main_id} cleared Stage 2 grace "
                f"in {member.guild.name} ({member.guild.id})."
            )

    async def check_basic_member_award(
        self,
        member: discord.Member,
        qualified_minutes: float | None = None,
    ) -> None:
        if Config.BASIC_MEMBER_THRESHOLD_MINS == 0:
            return

        role = member.guild.get_role(Config.BASIC_MEMBER_ROLE_ID)
        if not role:
            if member.guild.id not in self._warned_missing_basic:
                self._warned_missing_basic.add(member.guild.id)
                log.warning(
                    f"Basic Member check skipped in {member.guild.name} ({member.guild.id}): "
                    f"role {Config.BASIC_MEMBER_ROLE_ID} not found."
                )
            return
        self._warned_missing_basic.discard(member.guild.id)

        main_id = Config.get_main_id(member.id)
        excluded_set = set(Config.BASIC_MEMBER_EXCLUDED_ROLES)
        eligible = [
            m
            for m in get_linked_accounts(member.guild, main_id, member)
            if role not in m.roles and not any(r.id in excluded_set for r in m.roles)
        ]
        if not eligible:
            log.debug(
                f"Basic member check skipped for main={main_id} in {member.guild.name} ({member.guild.id}): "
                f"already has role or excluded."
            )
            return

        if qualified_minutes is None:
            current_data = await self.db.activity.get_user_data(main_id, member.guild.id)
            if not current_data:
                log.debug(
                    f"Basic member check skipped for main={main_id} in {member.guild.name} ({member.guild.id}): "
                    f"no user_activity row found."
                )
                return
            qual_mins = current_data["qualified_voice_minutes"]
        else:
            qual_mins = qualified_minutes
        if qual_mins < Config.BASIC_MEMBER_THRESHOLD_MINS:
            log.debug(
                f"Basic member threshold not met for main={main_id} in {member.guild.name} ({member.guild.id}): "
                f"{qual_mins:.1f}/{Config.BASIC_MEMBER_THRESHOLD_MINS} mins."
            )
            return

        if len(eligible) == 1:
            m = eligible[0]
            if await safe_edit_member_roles(m, add=(role,), role_label="Basic Member role"):
                log.info(
                    f"Awarded Basic Member role to {m.display_name} ({m.id}, main={main_id}) "
                    f"in {member.guild.name} ({member.guild.id}) - Qualified: {int(qual_mins)} mins"
                )
                await self.db.history.log_role(main_id, member.guild.id, role.name, action="ADDED")
        else:
            async def _award_one(target: discord.Member) -> bool:
                if await safe_edit_member_roles(target, add=(role,), role_label="Basic Member role"):
                    log.info(
                        f"Awarded Basic Member role to {target.display_name} ({target.id}, main={main_id}) "
                        f"in {member.guild.name} ({member.guild.id}) - Qualified: {int(qual_mins)} mins"
                    )
                    return True
                return False

            awarded_flags = await asyncio.gather(*(_award_one(m) for m in eligible))
            added_count = sum(1 for ok in awarded_flags if ok)
            if added_count:
                await self.db.history.log_roles_batch([(main_id, member.guild.id, role.name, "ADDED")] * added_count)

    async def run_inactivity_check(self, guilds) -> None:
        buf = self.bot.activity_tracker.buffer
        if buf.has_pending:
            flushed = await buf.flush()
            if not flushed:
                raise RuntimeError("Aborting inactivity check: failed to flush pending activity buffer")
        now = utc_now()
        for guild in guilds:
            await self._run_guild_inactivity_check(guild, now)

    async def _run_guild_inactivity_check(self, guild: discord.Guild, now) -> None:
        r1 = guild.get_role(Config.STAGE_1_ROLE_ID)
        r2 = guild.get_role(Config.STAGE_2_ROLE_ID)
        if not r1:
            if guild.id not in self._warned_missing_stage1:
                self._warned_missing_stage1.add(guild.id)
                log.warning(
                    f"Inactivity check skipped for {guild.name} ({guild.id}): Stage 1 role {Config.STAGE_1_ROLE_ID} not found."
                )
            return
        self._warned_missing_stage1.discard(guild.id)

        active_main_ids = list({Config.get_main_id(m.id) for m in guild.members if not m.bot})
        if not active_main_ids:
            log.debug(f"Inactivity check skipped for {guild.name} ({guild.id}): no non-bot members cached.")
            return
        data = await self.db.activity.get_inactive_users(
            guild.id, Config.STAGE_1_DAYS, user_ids=active_main_ids
        )
        sem = asyncio.Semaphore(3)
        uids_to_clear: set[int] = set()
        failed_clear_uids: set[int] = set()
        stage1_assigned = 0
        stage2_expired = 0
        member_ops: list[tuple[int, dict, discord.Member]] = []
        for uid, d in data.items():
            if Config.get_main_id(uid) != uid:
                log.debug(f"Inactivity check skipped alt user_activity row uid={uid} in {guild.name} ({guild.id}).")
                continue
            for m in get_linked_accounts(guild, uid):
                member_ops.append((uid, d, m))
        pace_delay = 0.05 if len(member_ops) > 10 else 0.0

        async def _process_member_inactivity(uid: int, d: dict, m: discord.Member) -> None:
            nonlocal stage1_assigned, stage2_expired
            inactive_days = (now - ensure_utc(d["last_active"])).days
            async with sem:
                if inactive_days >= Config.STAGE_1_DAYS:
                    if r1 not in m.roles:
                        remove_roles = (r2,) if (r2 and r2 in m.roles) else ()
                        if await safe_edit_member_roles(
                            m, add=(r1,), remove=remove_roles, role_label="Stage 1/2 role"
                        ):
                            stage1_assigned += 1
                            uids_to_clear.add(uid)
                            self._stage2_returned_at.pop((guild.id, uid), None)
                            log.info(
                                f"Inactivity check: Assigned Stage 1 role '{r1.name}' to {m.display_name} ({m.id}, {inactive_days}d inactive) in {guild.name} ({guild.id})."
                            )
                        else:
                            failed_clear_uids.add(uid)
                        if pace_delay:
                            await asyncio.sleep(pace_delay)
                    else:
                        if r2 and r2 in m.roles:
                            if await safe_edit_member_roles(m, remove=(r2,), role_label="Stage 2 role"):
                                stage2_expired += 1
                                log.info(
                                    f"Inactivity check: Removed leftover Stage 2 role '{r2.name}' from Stage 1 member {m.display_name} ({m.id}) in {guild.name} ({guild.id})."
                                )
                            else:
                                failed_clear_uids.add(uid)
                            if pace_delay:
                                await asyncio.sleep(pace_delay)
                        if d["returned_at"] is not None:
                            uids_to_clear.add(uid)
                            self._stage2_returned_at.pop((guild.id, uid), None)
                elif d["returned_at"] and (now - ensure_utc(d["returned_at"])).days >= Config.STAGE_2_GRACE_DAYS:
                    removed = True
                    if r2 and r2 in m.roles:
                        removed = await safe_edit_member_roles(
                            m, remove=(r2,), role_label="Stage 2 role"
                        )
                        if removed:
                            stage2_expired += 1
                            log.info(
                                f"Inactivity check: Removed expired Stage 2 role '{r2.name}' from {m.display_name} ({m.id}) in {guild.name} ({guild.id})."
                            )
                        if pace_delay:
                            await asyncio.sleep(pace_delay)
                    if removed:
                        uids_to_clear.add(uid)
                        self._stage2_returned_at.pop((guild.id, uid), None)
                    else:
                        failed_clear_uids.add(uid)

        if member_ops:
            await asyncio.gather(*(_process_member_inactivity(uid, d, m) for uid, d, m in member_ops))
        uids_to_clear -= failed_clear_uids
        if uids_to_clear:
            await self.db.activity.clear_returned_at_batch(guild.id, list(uids_to_clear))
        if stage1_assigned or stage2_expired or uids_to_clear:
            log.info(
                f"Inactivity check complete for {guild.name} ({guild.id}): candidates={len(data)}, "
                f"stage1_assigned={stage1_assigned}, stage2_expired={stage2_expired}, cleared_grace={len(uids_to_clear)}."
            )
        else:
            log.debug(
                f"Inactivity check complete for {guild.name} ({guild.id}): candidates={len(data)}, no role changes."
            )
