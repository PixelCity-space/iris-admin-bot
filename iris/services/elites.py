"""Weekly Elites calculation, role synchronization, and standings aggregation service."""

import asyncio
import datetime
import time
from collections import OrderedDict

import discord

from iris.config import ELITE_CATEGORY_CONFIG_MAP, Config, log
from iris.discord.role_sync import (
    delete_retired_role,
    ensure_guild_role,
    get_protected_role_ids,
    safe_edit_member_roles,
)
from iris.utils import ensure_utc, parse_color, utc_now


def select_top_eligible_elites(guild: discord.Guild, candidates, limit: int = 2) -> list[tuple[int, float | int]]:
    """Pick up to `limit` highest-ranked guild members not excluded by ELITE_EXCLUDE_ROLE_ID."""
    if not candidates or limit <= 0:
        return []
    exclude_role_id = Config.ELITE_EXCLUDE_ROLE_ID
    selected: list[tuple[int, float | int]] = []
    for row in candidates:
        uid, val = row[0], row[1]
        member = guild.get_member(uid)
        if not member:
            continue
        if exclude_role_id != 0 and any(r.id == exclude_role_id for r in member.roles):
            continue
        selected.append((uid, val))
        if len(selected) >= limit:
            break
    return selected


def select_eligible_elite(guild: discord.Guild, candidates):
    """Pick the highest-ranked guild member not excluded by ELITE_EXCLUDE_ROLE_ID."""
    top = select_top_eligible_elites(guild, candidates, limit=1)
    return top[0] if top else None


def build_categories(
    guild: discord.Guild,
    stats: dict,
    resolved_role_ids: dict[str, int] | None = None,
) -> dict[str, tuple]:
    """Map each Elite category to (winner_tuple, role_id)."""
    categories = {}
    for cat_id, cfg_key in ELITE_CATEGORY_CONFIG_MAP.items():
        candidates = stats.get(cat_id, [])
        winner = select_eligible_elite(guild, candidates)
        cfg = Config.ELITE_ROLES.get(cfg_key, {})
        role_id = resolved_role_ids.get(cfg_key, 0) if resolved_role_ids is not None else cfg.get("role_id", 0)
        categories[cat_id] = (winner, role_id)
    return categories


_WEEKLY_STATS_CACHE_TTL_SECONDS = 30.0
_WEEKLY_STATS_CACHE_MAX = 16


class ElitesService:
    """Domain service managing weekly Spotlight calculations, role sync, and Icon progress."""

    def __init__(self, db):
        self.db = db
        self._weekly_stats_cache: OrderedDict[tuple[int, datetime.date, datetime.date, int], tuple[float, dict]] = OrderedDict()

    async def _get_weekly_elite_stats_cached(
        self, guild_id: int, start_date: datetime.date, today: datetime.date
    ) -> dict:
        epoch = self.db.get_activity_epoch(guild_id)
        key = (guild_id, start_date, today, epoch)
        entry = self._weekly_stats_cache.get(key)
        if entry is not None:
            ts, cached_stats = entry
            if (time.monotonic() - ts) < _WEEKLY_STATS_CACHE_TTL_SECONDS:
                self._weekly_stats_cache.move_to_end(key)
                return {k: list(v) for k, v in cached_stats.items()}
            self._weekly_stats_cache.pop(key, None)

        stats = await self.db.elites.get_weekly_elite_stats(guild_id, start_date, today)
        self._weekly_stats_cache[key] = (time.monotonic(), {k: list(v) for k, v in stats.items()})
        self._weekly_stats_cache.move_to_end(key)
        while len(self._weekly_stats_cache) > _WEEKLY_STATS_CACHE_MAX:
            self._weekly_stats_cache.popitem(last=False)
        return stats

    async def setup_roles(self, guild: discord.Guild) -> dict[str, int]:
        """Create, sync, and clean up Elite roles from config/elites.json + DB state."""
        role_configs = Config.ELITE_ROLES
        db_states = await self.db.elites.get_elite_role_state(guild.id)
        protected_ids = get_protected_role_ids(guild)
        roles_by_name = {r.name: r for r in guild.roles}

        active_entries: dict[str, dict] = {
            key: data
            for key, data in role_configs.items()
            if key not in ("title", "footer", "retired_names")
            and isinstance(data, dict)
            and data.get("enabled", True) is not False
        }

        resolved_role_ids: dict[str, int] = {}
        active_role_ids: set[int] = set()
        config_updates: dict[str, int] = {}
        db_upserts: dict[str, int] = {}
        previous_names_to_check: list[tuple[str, str]] = []

        for key, data in active_entries.items():
            name = data.get("name", key)
            color_int = parse_color(data.get("color", "0xFFFFFF"), default=0xFFFFFF)
            cfg_role_id = int(data.get("role_id") or 0)
            db_role_id = db_states.get(key, 0)
            prev_names = [str(p) for p in data.get("previous_names", ()) if p]
            for prev_name in prev_names:
                previous_names_to_check.append((key, prev_name))

            role = await ensure_guild_role(
                guild,
                roles_by_name,
                name=name,
                color_int=color_int,
                cfg_role_id=cfg_role_id,
                fallback_role_id=db_role_id,
                previous_names=prev_names,
                active_role_ids=active_role_ids,
                protected_ids=protected_ids,
                edit_reason="Syncing elite role with config/elites.json",
                create_reason="Automated Elite System Setup",
                role_label="elite role",
            )
            if role is None:
                continue

            resolved_role_ids[key] = role.id
            active_role_ids.add(role.id)
            if cfg_role_id != role.id:
                config_updates[key] = role.id
            if db_states.get(key) != role.id:
                db_upserts[key] = role.id

        # Clean up orphaned/replaced roles (from previous_names, retired DB state, or retired_names).
        roles_to_delete: dict[int, tuple[discord.Role, str]] = {}

        for key, prev_name in previous_names_to_check:
            candidate = roles_by_name.get(prev_name)
            if candidate is not None and candidate.id not in active_role_ids and candidate.id not in protected_ids:
                roles_to_delete[candidate.id] = (candidate, f"Replaced previous role '{prev_name}' for '{key}'")

        db_deletes: list[str] = []
        for old_key, old_role_id in db_states.items():
            if old_key not in active_entries:
                db_deletes.append(old_key)
                if old_role_id not in active_role_ids and old_role_id not in protected_ids:
                    old_role = guild.get_role(old_role_id)
                    if old_role is not None:
                        roles_to_delete[old_role.id] = (old_role, f"Retired elite category '{old_key}'")
            elif old_role_id != resolved_role_ids.get(old_key):
                if old_role_id not in active_role_ids and old_role_id not in protected_ids:
                    old_role = guild.get_role(old_role_id)
                    if old_role is not None:
                        roles_to_delete[old_role.id] = (old_role, f"Replaced elite role for '{old_key}'")

        for retired_name in role_configs.get("retired_names", ()):
            if not isinstance(retired_name, str) or not retired_name:
                continue
            candidate = roles_by_name.get(retired_name)
            if candidate is not None and candidate.id not in active_role_ids and candidate.id not in protected_ids:
                roles_to_delete[candidate.id] = (candidate, f"Listed in retired_names ('{retired_name}')")

        for old_role, reason in roles_to_delete.values():
            await delete_retired_role(old_role, reason, role_label="Elite role")

        if db_upserts:
            await self.db.elites.upsert_elite_role_states_batch(guild.id, db_upserts)
        if db_deletes:
            await self.db.elites.delete_elite_role_states_batch(guild.id, db_deletes)

        if config_updates:
            if Config.update_elite_role_ids(config_updates):
                log.info("Updated config/elites.json with synced elite role IDs.")
            else:
                log.error("Failed to persist elite role IDs to config/elites.json.")

        return resolved_role_ids

    async def run_weekly_elites(
        self,
        guild: discord.Guild,
        now: datetime.datetime | None = None,
    ) -> None:
        now = now or utc_now()
        today = now.date()

        if now.weekday() != 0:
            return
        last_run = await self.db.elites.get_last_elites_run_date(guild.id)
        if last_run == today:
            log.debug(f"Weekly elites already completed today ({today}) for {guild.name}; skipping.")
            return

        log.info("Starting Weekly Elite calculation (silent role assignment)...")
        resolved_role_ids = await self.setup_roles(guild)

        start_date = today - datetime.timedelta(days=7)
        end_date = today - datetime.timedelta(days=1)
        stats = await self.db.elites.get_weekly_elite_stats(guild.id, start_date, end_date)
        categories = build_categories(guild, stats, resolved_role_ids=resolved_role_ids)

        last_elites = await self.db.elites.get_last_elites(guild.id)
        new_role_pairs: set[tuple[int, int]] = {
            (data[0], role_id)
            for data, role_id in categories.values()
            if data and role_id
        }
        roles_to_remove = set()
        for category, user_id in last_elites.items():
            member = guild.get_member(user_id)
            if member:
                cfg_key = ELITE_CATEGORY_CONFIG_MAP.get(category)
                role_id = resolved_role_ids.get(cfg_key, 0) if cfg_key else 0
                if role_id and (member.id, role_id) not in new_role_pairs:
                    roles_to_remove.add((member, role_id))

        async def _remove_prev_role(member: discord.Member, rid: int) -> None:
            role = guild.get_role(rid)
            if role and role in member.roles:
                await safe_edit_member_roles(member, remove=(role,), role_label="previous Elite role")

        if roles_to_remove:
            await asyncio.gather(*(_remove_prev_role(member, rid) for member, rid in roles_to_remove))

        hof_role_id = resolved_role_ids.get("hall_of_fame", 0)
        hof_role = guild.get_role(hof_role_id) if hof_role_id else None

        winners = []
        for cat_id, (data, role_id) in categories.items():
            if not data:
                continue
            role = guild.get_role(role_id) if role_id else None
            if role is None:
                cfg_key = ELITE_CATEGORY_CONFIG_MAP.get(cat_id)
                cfg = Config.ELITE_ROLES.get(cfg_key, {}) if cfg_key else {}
                if isinstance(cfg, dict) and cfg.get("enabled", True) is not False:
                    log.error(
                        f"Cannot record Elite win for category '{cat_id}' (user {data[0]}): "
                        f"Discord role unavailable (resolved role_id={role_id}) in {guild.name}."
                    )
                continue
            winners.append((cat_id, data[0], role_id))
        win_records = [(uid, guild.id, cat_id, today) for cat_id, uid, _rid in winners]
        unique_winner_uids = list({uid for _cat_id, uid, _rid in winners})

        await self.db.elites.log_elite_wins_batch(win_records)
        wins_totals = await self.db.elites.get_elite_wins_for_users(unique_winner_uids, guild.id)

        role_adds = []
        for _cat_id, uid, role_id in winners:
            member = guild.get_member(uid)
            role = guild.get_role(role_id) if role_id else None
            if member and role and role not in member.roles:
                role_adds.append(
                    safe_edit_member_roles(member, add=(role,), role_label="Elite role", raise_on_http=True)
                )

        hof_granted: set[int] = set()
        for _cat_id, uid, _role_id in winners:
            if uid in hof_granted:
                continue
            total_wins = wins_totals.get(uid, 0)
            if total_wins >= Config.ELITE_WIN_THRESHOLD:
                member = guild.get_member(uid)
                if member:
                    hof_granted.add(uid)
                    if hof_role is None:
                        hof_cfg = Config.ELITE_ROLES.get("hall_of_fame", {})
                        if isinstance(hof_cfg, dict) and hof_cfg.get("enabled", True) is not False:
                            log.error(
                                f"Cannot grant Hall of Fame role to {member.display_name} ({total_wins} wins): "
                                f"role unavailable in {guild.name}."
                            )
                    elif hof_role not in member.roles:
                        role_adds.append(
                            safe_edit_member_roles(member, add=(hof_role,), role_label="GOAT role", raise_on_http=True)
                        )
                        log.info(f"Granted GOAT / Hall of Fame role to {member.display_name} ({total_wins} wins)")

        if role_adds:
            await asyncio.gather(*role_adds)

        log.info(f"Weekly Elite silent update complete for {guild.name}: {len(winners)} category winners recorded.")

    async def get_weekly_standings_data(
        self,
        guild: discord.Guild,
        user_id: int,
        now: datetime.datetime | None = None,
    ) -> tuple[dict, dict, int, dict[str, tuple[int, float | int]], dict[str, int]]:
        now_utc = ensure_utc(now) if now is not None else utc_now()
        start_date = (now_utc - datetime.timedelta(days=now_utc.weekday())).date()
        today = now_utc.date()
        main_id = Config.get_main_id(user_id)

        stats, user_stats, wins_map = await asyncio.gather(
            self._get_weekly_elite_stats_cached(guild.id, start_date, today),
            self.db.elites.get_user_weekly_elite_stats(main_id, guild.id, start_date, today),
            self.db.elites.get_elite_wins(main_id, guild.id),
        )
        elite_data: dict[str, tuple[int, float | int, str]] = {}
        runner_ups: dict[str, tuple[int, float | int]] = {}
        role_ids: dict[str, int] = {}

        for cat_id, cfg_key in ELITE_CATEGORY_CONFIG_MAP.items():
            cfg = Config.ELITE_ROLES.get(cfg_key, {})
            if isinstance(cfg, dict):
                rid = int(cfg.get("role_id") or 0)
                role = guild.get_role(rid) if rid else None
                if role is None and cfg.get("name"):
                    role = discord.utils.get(guild.roles, name=cfg["name"])
                if role is not None:
                    role_ids[cat_id] = role.id

            top_two = select_top_eligible_elites(guild, stats.get(cat_id, []), limit=2)
            if top_two:
                uid, val = top_two[0]
                role_label = cfg.get("name", cat_id) if isinstance(cfg, dict) else cat_id
                elite_data[cat_id] = (uid, val, f"**{role_label}:** {{name}} ({{value}})")
                if len(top_two) > 1:
                    runner_ups[cat_id] = top_two[1]

        own_wins = sum(wins_map.values()) if wins_map else 0
        return elite_data, user_stats, own_wins, runner_ups, role_ids

    async def get_hall_of_fame_ranking(self, guild: discord.Guild, limit: int = 10):
        rows = await self.db.elites.get_elite_log_summary(guild.id)
        user_wins: dict[int, dict[str, int]] = {}
        for r in rows:
            user_wins.setdefault(r["user_id"], {})[r["category"]] = r["wins"]

        return sorted(
            user_wins.items(),
            key=lambda item: sum(item[1].values()),
            reverse=True,
        )[:limit]
