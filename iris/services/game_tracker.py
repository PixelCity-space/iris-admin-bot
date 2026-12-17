import asyncio
import datetime
import re
from collections import OrderedDict

import discord

from iris.config import Config, log
from iris.discord.members import get_linked_accounts
from iris.discord.role_sync import safe_edit_member_roles
from iris.utils import ensure_utc, utc_now

_RESOLVED_GAME_CACHE_MAX = 1024


class GameTracker:
    def __init__(self, db, bot):
        self.db = db
        self.bot = bot
        self.active_sessions: dict[tuple[int, int, str], datetime.datetime] = {}
        self.active_players: dict[tuple[int, int, str], set[int]] = {}
        self._missing_role_warned: set[tuple[int, str]] = set()
        self._default_games_src: dict[str, str] | None = None
        self._game_prefix_src: str | None = None
        self._lower_default_games: tuple[tuple[re.Pattern[str], str], ...] = ()
        self._resolved_game_cache: OrderedDict[str, str] = OrderedDict()

    def _get_lower_default_games(self) -> tuple[tuple[re.Pattern[str], str], ...]:
        if (
            self._default_games_src is None
            or self._default_games_src != Config.DEFAULT_GAMES
            or self._game_prefix_src != Config.GAME_ROLE_PREFIX
        ):
            self._default_games_src = dict(Config.DEFAULT_GAMES)
            self._game_prefix_src = Config.GAME_ROLE_PREFIX
            self._lower_default_games = tuple(
                (re.compile(rf"(?<!\w){re.escape(k)}(?!\w)", re.IGNORECASE), v)
                for k, v in sorted(Config.DEFAULT_GAMES.items(), key=lambda kv: len(kv[0]), reverse=True)
            )
            self._resolved_game_cache.clear()
        return self._lower_default_games

    async def load_franchises(self) -> None:
        self.active_sessions = await self.db.games.get_active_game_sessions()
        log.info(
            f"Loaded {len(Config.DEFAULT_GAMES)} configured game rules and "
            f"{len(self.active_sessions)} active game sessions."
        )

    def _resolve_game_role_name(self, activity_name: str) -> str:
        rules = self._get_lower_default_games()
        cached = self._resolved_game_cache.get(activity_name)
        if cached is not None:
            self._resolved_game_cache.move_to_end(activity_name)
            return cached

        base_name = activity_name
        for franchise_pattern, role_suffix in rules:
            if franchise_pattern.search(base_name):
                base_name = role_suffix
                break
        resolved = f"{Config.GAME_ROLE_PREFIX}{base_name}"
        self._resolved_game_cache[activity_name] = resolved
        self._resolved_game_cache.move_to_end(activity_name)
        while len(self._resolved_game_cache) > _RESOLVED_GAME_CACHE_MAX:
            self._resolved_game_cache.popitem(last=False)
        return resolved

    def _extract_activities(self, member: discord.Member) -> tuple[set[str], bool]:
        """Extract normalized game role names and Spotify status in a single activity pass."""
        games: set[str] = set()
        has_spotify = False
        if not member.guild:
            return games, has_spotify

        for activity in member.activities:
            atype = activity.type
            if atype == discord.ActivityType.playing and activity.name:
                games.add(self._resolve_game_role_name(activity.name))
            elif atype == discord.ActivityType.listening and activity.name == "Spotify":
                has_spotify = True
        return games, has_spotify

    @staticmethod
    def _is_role_eligible_game(game: str) -> bool:
        if Config.GAME_ROLE_PREFIX and game.startswith(Config.GAME_ROLE_PREFIX):
            return True
        return game in {f"{Config.GAME_ROLE_PREFIX}{suf}" for suf in Config.DEFAULT_GAMES.values()}

    async def _assign_game_role(
        self,
        member: discord.Member,
        main_id: int,
        game: str,
        members: list[discord.Member],
        roles_by_name: dict[str, discord.Role] | None = None,
        log_immediately: bool = True,
    ) -> bool:
        if not self._is_role_eligible_game(game):
            log.debug(f"Skipping auto-role for non-eligible game '{game}' (guild={member.guild.id}, main={main_id}).")
            return False
        role = roles_by_name.get(game) if roles_by_name is not None else discord.utils.get(member.guild.roles, name=game)
        if not role:
            warn_key = (member.guild.id, game)
            if warn_key not in self._missing_role_warned:
                self._missing_role_warned.add(warn_key)
                log.warning(
                    f"Missing Discord role '{game}' in {member.guild.name} ({member.guild.id}); "
                    f"skipping auto-role assignment."
                )
            return False
        self._missing_role_warned.discard((member.guild.id, game))

        newly_assigned = False
        for target in members:
            if role in target.roles:
                continue
            if await safe_edit_member_roles(target, add=(role,), role_label="game role"):
                newly_assigned = True
                log.info(
                    f"Assigned {game} to {target.name} ({target.id}) "
                    f"(main={main_id}, guild={member.guild.id})"
                )
                if log_immediately:
                    await self.db.history.log_role(main_id, member.guild.id, game, action="ADDED")
        return newly_assigned

    async def _stop_session(self, main_id: int, guild_id: int, game_name: str, is_spotify: bool = False) -> None:
        key = (main_id, guild_id, game_name)
        start_time = await self.db.games.end_game_session(main_id, guild_id, game_name)
        in_memory_start = self.active_sessions.pop(key, None)
        if in_memory_start is not None:
            if start_time is None:
                log.warning(
                    f"Game session drift: active in memory but missing in DB "
                    f"(game='{game_name}', main={main_id}, guild={guild_id}); using memory start_time."
                )
            start_time = in_memory_start

        if not start_time:
            log.debug(
                f"Ignoring stop_session for '{game_name}' (main={main_id}, guild={guild_id}): no active start_time."
            )
            return

        duration = (utc_now() - ensure_utc(start_time)).total_seconds() / 60
        if duration <= 0.1:
            log.debug(f"Ignored short session ({duration:.2f}m) for main={main_id}, game='{game_name}' in guild={guild_id}.")
            return

        if is_spotify:
            await self.db.activity.add_spotify_minutes(main_id, guild_id, duration)
            log.info(f"Logged {duration:.2f}m of Spotify for main={main_id} in guild={guild_id}")
        else:
            await self.db.games.add_game_minutes(main_id, guild_id, game_name, duration)
            log.info(f"Logged {duration:.2f}m of {game_name} for main={main_id} in guild={guild_id}")

    async def sync_guild_games_on_ready(self, guild: discord.Guild, human_members: list[discord.Member]) -> None:
        """Batch-reconcile all guild members' game sessions and roles on startup/reconnect."""
        now = utc_now()
        member_games: dict[int, tuple[discord.Member, int, set[str], bool]] = {}
        current_game_keys: set[tuple[int, int, str]] = set()
        current_spotify_keys: set[tuple[int, int, str]] = set()
        for m in human_members:
            if m.bot or not m.guild:
                continue
            main_id = Config.get_main_id(m.id)
            games, has_spotify = self._extract_activities(m)
            member_games[m.id] = (m, main_id, games, has_spotify)
            for game in games:
                current_game_keys.add((main_id, guild.id, game))
            if has_spotify:
                current_spotify_keys.add((main_id, guild.id, "Spotify"))

        stale_stops: list[tuple[int, int, str]] = []
        for key, players in list(self.active_players.items()):
            main_id, gid, game = key
            if gid != guild.id:
                continue
            for uid in list(players):
                entry = member_games.get(uid)
                if entry is None or game not in entry[2]:
                    players.discard(uid)
            if not players:
                self.active_players.pop(key, None)
                stale_stops.append((main_id, gid, game))

        stale_game_set = set(stale_stops)
        stale_spotify: list[tuple[int, int, str]] = []
        for key in list(self.active_sessions.keys()):
            _mid, gid, name = key
            if gid != guild.id:
                continue
            if name == "Spotify":
                if key not in current_spotify_keys:
                    stale_spotify.append(key)
            elif key not in current_game_keys and not self.active_players.get(key) and key not in stale_game_set:
                stale_stops.append(key)
                stale_game_set.add(key)

        stale_spotify_set = set(stale_spotify)
        all_stale = stale_stops + stale_spotify
        if all_stale:
            ended = await self.db.games.end_game_sessions_batch(all_stale)
            minute_records: list[tuple[int, int, str, float]] = []
            spotify_records: list[tuple[int, int, float]] = []
            for key in all_stale:
                start_time = ended.get(key)
                if key in self.active_sessions:
                    start_time = self.active_sessions.pop(key)
                if not start_time:
                    log.warning(
                        f"Game startup sync skipped stale session without start_time: "
                        f"main={key[0]}, guild={key[1]}, game={key[2]!r}"
                    )
                    continue
                duration = (now - ensure_utc(start_time)).total_seconds() / 60
                if duration <= 0.1:
                    continue
                if key in stale_spotify_set:
                    spotify_records.append((key[0], key[1], duration))
                else:
                    minute_records.append((key[0], key[1], key[2], duration))
            if spotify_records and minute_records:
                await asyncio.gather(
                    self.db.activity.add_spotify_minutes_batch(spotify_records),
                    self.db.games.add_game_minutes_batch(minute_records),
                )
            elif spotify_records:
                await self.db.activity.add_spotify_minutes_batch(spotify_records)
            elif minute_records:
                await self.db.games.add_game_minutes_batch(minute_records)

        sessions_to_start: list[tuple[int, int, str, datetime.datetime]] = []
        for m, main_id, _current_games, has_spotify in member_games.values():
            if has_spotify:
                self.active_players.setdefault((main_id, guild.id, "Spotify"), set()).add(m.id)

        for key in current_spotify_keys:
            if key not in self.active_sessions:
                self.active_sessions[key] = now
                sessions_to_start.append((key[0], key[1], key[2], now))

        role_assignments: list[tuple[discord.Member, int, str]] = []
        queued_role_keys: set[tuple[int, str]] = set()
        for m, main_id, current_games, _has_spotify in member_games.values():
            for game in current_games:
                key = (main_id, guild.id, game)
                players = self.active_players.setdefault(key, set())
                players.add(m.id)
                if len(players) == 1 and key not in self.active_sessions:
                    self.active_sessions[key] = now
                    sessions_to_start.append((main_id, guild.id, game, now))
                role_key = (main_id, game)
                if role_key not in queued_role_keys:
                    queued_role_keys.add(role_key)
                    role_assignments.append((m, main_id, game))

        await self.db.games.start_game_sessions_batch(sessions_to_start)

        assigned_count = 0
        if role_assignments:
            roles_by_name = {r.name: r for r in guild.roles}
            sem = asyncio.Semaphore(3)
            pace_delay = 0.05 if len(role_assignments) > 10 else 0.0

            async def _assign_guarded(m_obj: discord.Member, mid: int, game_name: str):
                async with sem:
                    linked = get_linked_accounts(guild, mid, m_obj)
                    assigned = await self._assign_game_role(
                        m_obj,
                        mid,
                        game_name,
                        linked,
                        roles_by_name=roles_by_name,
                        log_immediately=False,
                    )
                    if assigned and pace_delay:
                        await asyncio.sleep(pace_delay)
                return (mid, guild.id, game_name, True) if assigned else None

            results = await asyncio.gather(*(_assign_guarded(m_obj, mid, g) for m_obj, mid, g in role_assignments))
            activity_records = [r for r in results if r is not None]
            assigned_count = len(activity_records)
            if activity_records:
                await asyncio.gather(
                    self.db.games.update_game_activities_batch(activity_records),
                    self.db.history.log_roles_batch([(mid, gid, gname, "ADDED") for mid, gid, gname, _ in activity_records]),
                )
        if all_stale or sessions_to_start or assigned_count:
            log.info(
                f"Game startup sync for {guild.name} ({guild.id}): ended={len(all_stale)}, "
                f"started={len(sessions_to_start)}, roles_assigned={assigned_count}."
            )
        else:
            log.debug(f"Game startup sync for {guild.name} ({guild.id}): no active or stale sessions.")

    async def handle_presence_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.bot or not after.guild:
            return
        if before.activities == after.activities:
            return

        main_id = Config.get_main_id(after.id)
        before_games, before_spotify = self._extract_activities(before)
        after_games, after_spotify = self._extract_activities(after)

        if after_spotify and not before_spotify:
            key = (main_id, after.guild.id, "Spotify")
            players = self.active_players.setdefault(key, set())
            players.add(after.id)
            if len(players) == 1 and key not in self.active_sessions:
                now = utc_now()
                self.active_sessions[key] = now
                await self.db.games.start_game_session(main_id, after.guild.id, "Spotify", now)
                log.debug(f"Started Spotify session: main={main_id}, guild={after.guild.id}")

        if before_spotify and not after_spotify:
            key = (main_id, after.guild.id, "Spotify")
            players = self.active_players.get(key)
            if players is not None:
                players.discard(after.id)
                if not players:
                    self.active_players.pop(key, None)
                    await self._stop_session(main_id, after.guild.id, "Spotify", is_spotify=True)
            else:
                await self._stop_session(main_id, after.guild.id, "Spotify", is_spotify=True)

        for game in (after_games - before_games):
            key = (main_id, after.guild.id, game)
            players = self.active_players.setdefault(key, set())
            if after.id in players:
                continue
            players.add(after.id)

            if len(players) == 1:
                if key not in self.active_sessions:
                    now = utc_now()
                    self.active_sessions[key] = now
                    await self.db.games.start_game_session(main_id, after.guild.id, game, now)
                    log.debug(f"Started game session: main={main_id}, guild={after.guild.id}, game='{game}'")

                linked_members = get_linked_accounts(after.guild, main_id, after)
                bot_assigned = await self._assign_game_role(after, main_id, game, linked_members)
                if bot_assigned:
                    await self.db.games.update_game_activity(main_id, after.guild.id, game, bot_assigned=True)

        for game in (before_games - after_games):
            key = (main_id, after.guild.id, game)
            existing_players = self.active_players.get(key)
            if existing_players is not None:
                existing_players.discard(after.id)
                if not existing_players:
                    self.active_players.pop(key, None)
                    await self._stop_session(main_id, after.guild.id, game, is_spotify=False)
            else:
                log.debug(
                    f"Skipped stopping untracked game session '{game}' for member={after.id} (main={main_id}) in guild={after.guild.id}."
                )

    async def handle_member_remove(self, member: discord.Member) -> None:
        """Close active game/Spotify sessions for a departing member when no linked account remains active."""
        if member.bot or not member.guild:
            return
        guild_id = member.guild.id
        main_id = Config.get_main_id(member.id)
        for key in list(self.active_players.keys()):
            if key[0] != main_id or key[1] != guild_id:
                continue
            players = self.active_players[key]
            if member.id in players:
                players.discard(member.id)
                if not players:
                    self.active_players.pop(key, None)
                    log.debug(
                        f"Closing game/Spotify session '{key[2]}' on member departure: "
                        f"member={member.id}, main={main_id}, guild={guild_id}."
                    )
                    await self._stop_session(main_id, guild_id, key[2], is_spotify=(key[2] == "Spotify"))

    async def cleanup_inactive_roles(self, bot) -> None:
        for guild in bot.guilds:
            await self._cleanup_guild_inactive_roles(guild)

    async def _cleanup_guild_inactive_roles(self, guild: discord.Guild) -> None:
        inactive = await self.db.games.get_inactive_games(guild.id, days=Config.INACTIVE_GAME_DAYS)
        if not inactive:
            return

        roles_by_name = {r.name: r for r in guild.roles}
        sem = asyncio.Semaphore(5)
        removals_to_db: list[tuple[int, int, str]] = []
        role_logs: list[tuple[int, int, str, str]] = []

        async def _remove_one(uid: int, role_name: str) -> None:
            targets = get_linked_accounts(guild, uid)
            if not targets:
                log.debug(
                    f"Skipping inactive game role '{role_name}' cleanup for departed/uncached user {uid} in {guild.name}."
                )
                return
            role = roles_by_name.get(role_name)
            if not role:
                warn_key = (guild.id, role_name)
                if warn_key not in self._missing_role_warned:
                    self._missing_role_warned.add(warn_key)
                    log.warning(
                        f"Missing Discord role '{role_name}' in {guild.name} ({guild.id}) during inactive cleanup."
                    )
                return
            removed_any = False
            for member in targets:
                if role in member.roles:
                    async with sem:
                        if await safe_edit_member_roles(member, remove=(role,), role_label="inactive game role"):
                            log.info(
                                f"Removed inactive role {role_name} from {member.name} ({member.id}, main={uid}) "
                                f"in {guild.name} ({guild.id}) ({Config.INACTIVE_GAME_DAYS} days inactivity)"
                            )
                            removed_any = True
                            role_logs.append((uid, guild.id, role_name, "REMOVED"))
            if removed_any:
                removals_to_db.append((uid, guild.id, role_name))

        await asyncio.gather(*(_remove_one(uid, role_name) for uid, role_name in inactive))
        if removals_to_db:
            await asyncio.gather(
                self.db.games.clear_bot_assigned_batch(removals_to_db),
                self.db.history.log_roles_batch(role_logs),
            )
            log.info(
                f"Inactive game role cleanup complete for {guild.name} ({guild.id}): "
                f"removed {len(removals_to_db)} role(s)."
            )
        else:
            log.debug(
                f"Inactive game role cleanup complete for {guild.name} ({guild.id}): "
                f"{len(inactive)} candidate(s), 0 roles removed."
            )
