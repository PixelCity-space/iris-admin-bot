import asyncio

import discord

from iris.config import Config, log
from iris.services.inactivity import InactivityService
from iris.utils import ensure_utc, utc_now


class GameTracker:
    def __init__(self, db, bot):
        self.db = db
        self.bot = bot
        self.active_sessions: dict[tuple[int, int], object] = {}
        self.active_players: dict[tuple[int, int, str], set[int]] = {}
        self._missing_role_warned: set[tuple[int, str]] = set()
        self._default_games_src: dict[str, str] | None = None
        self._lower_default_games: tuple[tuple[str, str], ...] = ()

    def _get_lower_default_games(self) -> tuple[tuple[str, str], ...]:
        if self._default_games_src is None or self._default_games_src != Config.DEFAULT_GAMES:
            self._default_games_src = dict(Config.DEFAULT_GAMES)
            self._lower_default_games = tuple((k.lower(), v) for k, v in Config.DEFAULT_GAMES.items())
        return self._lower_default_games

    async def load_franchises(self) -> None:
        self.active_sessions = await self.db.games.get_active_game_sessions()
        log.info(
            f"Loaded {len(Config.DEFAULT_GAMES)} configured game rules and "
            f"{len(self.active_sessions)} active game sessions."
        )

    def _extract_activities(self, member: discord.Member) -> tuple[set[str], bool]:
        """Extract normalized game role names and Spotify status in a single activity pass."""
        games: set[str] = set()
        has_spotify = False
        if not member.guild:
            return games, has_spotify

        rules = self._get_lower_default_games()
        prefix = Config.GAME_ROLE_PREFIX
        for activity in member.activities:
            atype = activity.type
            if atype == discord.ActivityType.playing and activity.name:
                base_name = activity.name
                base_lower = base_name.lower()
                for franchise_lower, role_suffix in rules:
                    if franchise_lower in base_lower:
                        base_name = role_suffix
                        break
                games.add(f"{prefix}{base_name}")
            elif atype == discord.ActivityType.listening and activity.name == "Spotify":
                has_spotify = True
        return games, has_spotify

    def _get_games(self, member: discord.Member) -> set[str]:
        games, _ = self._extract_activities(member)
        return games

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

        for target in members:
            if role not in target.roles:
                try:
                    await target.add_roles(role)
                    log.info(f"Assigned {game} to {target.name}")
                    if log_immediately:
                        await self.db.activity.log_role(main_id, member.guild.id, game, action="ADDED")
                except discord.Forbidden:
                    log.warning(
                        f"Forbidden: Could not assign game role '{game}' to {target.display_name} ({target.id}) in {member.guild.name}."
                    )
        return True

    async def _stop_session(self, main_id: int, guild_id: int, game_name: str, is_spotify: bool = False) -> None:
        key = (main_id, guild_id, game_name)
        start_time = await self.db.games.end_game_session(main_id, guild_id, game_name)
        if key in self.active_sessions:
            start_time = self.active_sessions.pop(key)

        if not start_time:
            return

        duration = (utc_now() - ensure_utc(start_time)).total_seconds() / 60
        if duration <= 0.1:
            return

        if is_spotify:
            await self.db.activity.add_spotify_minutes(main_id, guild_id, duration)
            log.info(f"Logged {duration:.2f}m of Spotify for Main ID {main_id}")
        else:
            await self.db.games.add_game_minutes(main_id, guild_id, game_name, duration)
            log.info(f"Logged {duration:.2f}m of {game_name} for Main ID {main_id}")

    async def sync_member_games(self, member: discord.Member) -> None:
        """Idempotently sync a member's active game presence (safe on gateway reconnect)."""
        if member.bot or not member.guild:
            return

        main_id = Config.get_main_id(member.id)
        now = utc_now()
        current_games = self._get_games(member)

        # Reconcile games this member is no longer playing after a reconnect.
        stale_keys = [
            key
            for key, players in self.active_players.items()
            if key[0] == main_id and key[1] == member.guild.id and key[2] not in current_games and member.id in players
        ]
        for key in stale_keys:
            players = self.active_players[key]
            players.discard(member.id)
            if not players:
                self.active_players.pop(key, None)
                await self._stop_session(main_id, member.guild.id, key[2], is_spotify=False)

        for game in current_games:
            key = (main_id, member.guild.id, game)
            players = self.active_players.setdefault(key, set())
            if member.id in players:
                continue
            players.add(member.id)

            if len(players) == 1:
                if key not in self.active_sessions:
                    self.active_sessions[key] = now
                    await self.db.games.start_game_session(main_id, member.guild.id, game, now)

                bot_assigned = await self._assign_game_role(member, main_id, game, [member])
                if bot_assigned:
                    await self.db.games.update_game_activity(main_id, member.guild.id, game, bot_assigned=True)

    async def sync_guild_games_on_ready(self, guild: discord.Guild, human_members: list[discord.Member]) -> None:
        """Batch-reconcile all guild members' game sessions and roles on startup/reconnect."""
        now = utc_now()
        member_games: dict[int, tuple[discord.Member, int, set[str]]] = {}
        for m in human_members:
            if m.bot or not m.guild:
                continue
            member_games[m.id] = (m, Config.get_main_id(m.id), self._get_games(m))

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

        if stale_stops:
            await asyncio.gather(*(self._stop_session(mid, gid, game, is_spotify=False) for mid, gid, game in stale_stops))

        sessions_to_start: list[tuple[int, int, str, object]] = []
        role_assignments: list[tuple[discord.Member, int, str]] = []
        for m, main_id, current_games in member_games.values():
            for game in current_games:
                key = (main_id, guild.id, game)
                players = self.active_players.setdefault(key, set())
                if m.id in players:
                    continue
                players.add(m.id)
                if len(players) == 1:
                    if key not in self.active_sessions:
                        self.active_sessions[key] = now
                        sessions_to_start.append((main_id, guild.id, game, now))
                    role_assignments.append((m, main_id, game))

        await self.db.games.start_game_sessions_batch(sessions_to_start)

        if role_assignments:
            roles_by_name = {r.name: r for r in guild.roles}
            sem = asyncio.Semaphore(5)

            async def _assign_guarded(m_obj: discord.Member, mid: int, game_name: str):
                async with sem:
                    assigned = await self._assign_game_role(
                        m_obj,
                        mid,
                        game_name,
                        [m_obj],
                        roles_by_name=roles_by_name,
                        log_immediately=False,
                    )
                return (mid, guild.id, game_name, True) if assigned else None

            results = await asyncio.gather(*(_assign_guarded(m_obj, mid, g) for m_obj, mid, g in role_assignments))
            activity_records = [r for r in results if r is not None]
            if activity_records:
                await asyncio.gather(
                    self.db.games.update_game_activities_batch(activity_records),
                    self.db.activity.log_roles_batch([(mid, gid, gname, "ADDED") for mid, gid, gname, _ in activity_records]),
                )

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
            if key not in self.active_sessions:
                now = utc_now()
                self.active_sessions[key] = now
                await self.db.games.start_game_session(main_id, after.guild.id, "Spotify", now)

        if before_spotify and not after_spotify:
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

                linked_members = InactivityService.get_linked_accounts(after.guild, main_id, after)
                bot_assigned = await self._assign_game_role(after, main_id, game, linked_members)
                if bot_assigned:
                    await self.db.games.update_game_activity(main_id, after.guild.id, game, bot_assigned=True)

        for game in (before_games - after_games):
            key = (main_id, after.guild.id, game)
            players = self.active_players.get(key)
            if players is not None:
                players.discard(after.id)
                if not players:
                    self.active_players.pop(key, None)
                    await self._stop_session(main_id, after.guild.id, game, is_spotify=False)

    async def cleanup_inactive_roles(self, bot) -> None:
        for guild in bot.guilds:
            inactive = await self.db.games.get_inactive_games(guild.id, days=Config.INACTIVE_GAME_DAYS)
            if not inactive:
                continue

            roles_by_name = {r.name: r for r in guild.roles}
            sem = asyncio.Semaphore(5)
            removals_to_db: list[tuple[int, int, str]] = []
            role_logs: list[tuple[int, int, str, str]] = []

            async def _remove_one(uid: int, role_name: str) -> None:
                member = guild.get_member(uid)
                if not member:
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
                if role in member.roles:
                    async with sem:
                        try:
                            await member.remove_roles(role)
                            log.info(
                                f"Removed inactive role {role_name} from {member.name} "
                                f"({Config.INACTIVE_GAME_DAYS} days inactivity)"
                            )
                            removals_to_db.append((uid, guild.id, role_name))
                            role_logs.append((uid, guild.id, role_name, "REMOVED"))
                        except discord.Forbidden:
                            log.warning(
                                f"Forbidden: Could not remove inactive game role '{role_name}' from {member.display_name} ({member.id}) in {guild.name}."
                            )

            await asyncio.gather(*(_remove_one(uid, role_name) for uid, role_name in inactive))
            if removals_to_db:
                await asyncio.gather(
                    self.db.games.remove_game_activities_batch(removals_to_db),
                    self.db.activity.log_roles_batch(role_logs),
                )
