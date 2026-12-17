"""Weekly Elites calculation, role synchronization, and standings aggregation service."""

import asyncio
import datetime
import time
from collections import OrderedDict

import discord

from iris.config import ELITE_CATEGORY_CONFIG_MAP, Config, Messages, log
from iris.discord.role_provisioning import sync_elite_roles
from iris.discord.role_sync import safe_edit_member_roles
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


def _get_elite_category_config(cat_id: str) -> dict | None:
    cfg_key = ELITE_CATEGORY_CONFIG_MAP.get(cat_id)
    cfg = Config.ELITE_ROLES.get(cfg_key) if cfg_key else None
    if cfg is not None and not isinstance(cfg, dict):
        raise TypeError(f"Config.ELITE_ROLES[{cfg_key!r}] must be a dict, got {type(cfg).__name__}")
    return cfg


def is_elite_category_enabled(cat_id: str) -> bool:
    """Return True if the Spotlight category is enabled in Config.ELITE_ROLES."""
    cfg = _get_elite_category_config(cat_id)
    return cfg is None or cfg.get("enabled", True) is not False


def resolve_elite_role(
    guild: discord.Guild,
    cat_id: str,
    *,
    role_ids: dict[str, int] | None = None,
) -> discord.Role | None:
    """Resolve the Discord Role for a Spotlight category using pre-resolved IDs, config role_id, or name fallback."""
    rid = (role_ids or {}).get(cat_id)
    role = guild.get_role(rid) if rid else None
    if role is not None:
        return role

    cfg = _get_elite_category_config(cat_id)
    if cfg is None:
        return None
    cfg_rid = int(cfg.get("role_id") or 0)
    role = guild.get_role(cfg_rid) if cfg_rid else None
    if role is None and cfg.get("name"):
        role = discord.utils.get(guild.roles, name=cfg["name"])
        if role is not None:
            log.warning(
                f"Spotlight fell back to name lookup '{cfg['name']}' -> role {role.id} "
                f"(cat={cat_id}, guild={getattr(guild, 'id', None)}, role_id={rid or cfg_rid})."
            )
    return role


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
            log.debug(f"Elite candidate {uid} skipped in {guild.name}: member not cached/departed.")
            continue
        if exclude_role_id != 0 and any(r.id == exclude_role_id for r in member.roles):
            log.debug(f"Elite candidate {uid} ({member.display_name}) skipped in {guild.name}: has exclude role {exclude_role_id}.")
            continue
        selected.append((uid, val))
        if len(selected) >= limit:
            break
    return selected


def build_categories(
    guild: discord.Guild,
    stats: dict,
    resolved_role_ids: dict[str, int] | None = None,
) -> dict[str, tuple]:
    """Map each Elite category to (winner_tuple, role_id)."""
    categories = {}
    for cat_id, cfg_key in ELITE_CATEGORY_CONFIG_MAP.items():
        candidates = stats.get(cat_id, [])
        top = select_top_eligible_elites(guild, candidates, limit=1)
        winner = top[0] if top else None
        cfg = Config.ELITE_ROLES.get(cfg_key)
        if cfg is not None and not isinstance(cfg, dict):
            raise TypeError(f"Config.ELITE_ROLES[{cfg_key!r}] must be a dict, got {type(cfg).__name__}")
        role_id = resolved_role_ids.get(cfg_key, 0) if resolved_role_ids is not None else (cfg.get("role_id", 0) if cfg else 0)
        categories[cat_id] = (winner, role_id)
    return categories


_WEEKLY_STATS_CACHE_TTL_SECONDS = 30.0
_WEEKLY_STATS_CACHE_MAX = 16
_USER_WEEKLY_CACHE_MAX = 128


class ElitesService:
    """Domain service managing weekly Spotlight calculations, role sync, and Icon progress."""

    def __init__(self, db):
        self.db = db
        self._weekly_stats_cache: OrderedDict[tuple[int, datetime.date, datetime.date, int], tuple[float, dict]] = OrderedDict()
        self._user_weekly_cache: OrderedDict[
            tuple[int, int, datetime.date, datetime.date, int], tuple[float, dict, int]
        ] = OrderedDict()

    async def _get_weekly_elite_stats_cached(
        self, guild_id: int, start_date: datetime.date, today: datetime.date
    ) -> dict:
        epoch = self.db.get_epoch("elites", guild_id)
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

    async def _get_user_weekly_and_wins_cached(
        self, guild_id: int, main_id: int, start_date: datetime.date, today: datetime.date
    ) -> tuple[dict, int]:
        epoch = self.db.get_epoch("elites", guild_id)
        key = (guild_id, main_id, start_date, today, epoch)
        entry = self._user_weekly_cache.get(key)
        if entry is not None:
            ts, cached_user_stats, cached_wins = entry
            if (time.monotonic() - ts) < _WEEKLY_STATS_CACHE_TTL_SECONDS:
                self._user_weekly_cache.move_to_end(key)
                return dict(cached_user_stats), cached_wins
            self._user_weekly_cache.pop(key, None)

        user_stats, wins_map = await asyncio.gather(
            self.db.elites.get_user_weekly_elite_stats(main_id, guild_id, start_date, today),
            self.db.elites.get_elite_wins(main_id, guild_id),
        )
        own_wins = sum(wins_map.values()) if wins_map else 0
        self._user_weekly_cache[key] = (time.monotonic(), dict(user_stats), own_wins)
        self._user_weekly_cache.move_to_end(key)
        while len(self._user_weekly_cache) > _USER_WEEKLY_CACHE_MAX:
            self._user_weekly_cache.popitem(last=False)
        return user_stats, own_wins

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

        log.info(f"Starting Weekly Elite calculation for {guild.name} ({guild.id})...")
        resolved_role_ids = await sync_elite_roles(guild, self.db.elites)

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
            if not member:
                log.debug(
                    f"Skipped removing previous Elite role for category '{category}' "
                    f"(user={user_id}, guild={guild.id}): member not in guild cache."
                )
                continue
            cfg_key = ELITE_CATEGORY_CONFIG_MAP.get(category)
            role_id = resolved_role_ids.get(cfg_key, 0) if cfg_key else 0
            if not role_id:
                log.warning(
                    f"Could not resolve previous Elite role for category '{category}' "
                    f"(user={user_id}, guild={guild.id}) during removal check."
                )
            elif (member.id, role_id) not in new_role_pairs:
                roles_to_remove.add((member, role_id))

        async def _remove_prev_role(member: discord.Member, rid: int) -> None:
            role = guild.get_role(rid)
            if role is None:
                log.warning(f"Previous Elite role id={rid} missing in {guild.name} ({guild.id}) for user={member.id}.")
                return
            if role in member.roles:
                removed = await safe_edit_member_roles(member, remove=(role,), role_label="previous Elite role")
                if removed:
                    log.info(
                        f"Removed previous Elite role '{role.name}' ({role.id}) from "
                        f"{member.display_name} ({member.id}) in {guild.name} ({guild.id})."
                    )
                else:
                    log.warning(
                        f"Failed to remove previous Elite role '{role.name}' ({role.id}) from "
                        f"{member.display_name} ({member.id}) in {guild.name} ({guild.id})."
                    )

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
                        f"Cannot record Elite win for category '{cat_id}' (user={data[0]}): "
                        f"Discord role unavailable (resolved role_id={role_id}) in {guild.name} ({guild.id})."
                    )
                continue
            winners.append((cat_id, data[0], role_id))
            log.info(f"Elite winner resolved: cat={cat_id}, user={data[0]}, role={role_id}, guild={guild.id}")
        win_records = [(uid, guild.id, cat_id, today) for cat_id, uid, _rid in winners]
        unique_winner_uids = list({uid for _cat_id, uid, _rid in winners})

        # Compute cumulative totals BEFORE persisting wins, so role grants execute first.
        # If role assignment raises on Discord HTTP error, win_date isn't locked for the week.
        wins_before = await self.db.elites.get_elite_wins_for_users(unique_winner_uids, guild.id)
        new_win_counts: dict[int, int] = {}
        for _cat_id, uid, _rid in winners:
            new_win_counts[uid] = new_win_counts.get(uid, 0) + 1
        wins_totals = {uid: wins_before.get(uid, 0) + new_win_counts[uid] for uid in unique_winner_uids}

        role_adds = []
        hof_candidates: list[tuple[int, discord.Member, int]] = []
        for _cat_id, uid, role_id in winners:
            member = guild.get_member(uid)
            if member is None:
                log.warning(
                    f"Cannot grant Elite role {role_id} to winner {uid} in {guild.name} ({guild.id}): "
                    f"member not found in guild cache."
                )
                continue
            role = guild.get_role(role_id) if role_id else None
            if role and role not in member.roles:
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
                                f"Cannot grant Hall of Fame role to {member.display_name} ({member.id}, {total_wins} wins): "
                                f"role unavailable in {guild.name} ({guild.id})."
                            )
                    elif hof_role not in member.roles:
                        idx = len(role_adds)
                        role_adds.append(
                            safe_edit_member_roles(member, add=(hof_role,), role_label="GOAT role", raise_on_http=True)
                        )
                        hof_candidates.append((idx, member, total_wins))

        if role_adds:
            outcomes = await asyncio.gather(*role_adds)
            for idx, member, total_wins in hof_candidates:
                if outcomes[idx]:
                    log.info(
                        f"Granted GOAT / Hall of Fame role to {member.display_name} ({member.id}, {total_wins} wins) "
                        f"in {guild.name} ({guild.id})."
                    )

        await self.db.elites.log_elite_wins_batch(win_records)
        await self.db.elites.record_elites_run_date(guild.id, today)

        log.info(f"Weekly Elite update complete for {guild.name} ({guild.id}): {len(winners)} category winners recorded.")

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

        stats, (user_stats, own_wins) = await asyncio.gather(
            self._get_weekly_elite_stats_cached(guild.id, start_date, today),
            self._get_user_weekly_and_wins_cached(guild.id, main_id, start_date, today),
        )
        elite_data: dict[str, tuple[int, float | int]] = {}
        runner_ups: dict[str, tuple[int, float | int]] = {}
        role_ids: dict[str, int] = {}

        for cat_id in ELITE_CATEGORY_CONFIG_MAP:
            if not is_elite_category_enabled(cat_id):
                continue
            role = resolve_elite_role(guild, cat_id)
            if role is not None:
                role_ids[cat_id] = role.id

            top_two = select_top_eligible_elites(guild, stats.get(cat_id, []), limit=2)
            if top_two:
                uid, val = top_two[0]
                elite_data[cat_id] = (uid, val)
                if len(top_two) > 1:
                    runner_ups[cat_id] = top_two[1]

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
