import discord

from iris.config import Config, log
from iris.services.inactivity import InactivityService
from iris.utils import ensure_utc, utc_now


class GameTracker:
    def __init__(self, db, bot):
        self.db = db
        self.bot = bot
        self.active_sessions: dict[tuple[int, int, str], object] = {}
        self.active_players: dict[tuple[int, int, str], set[int]] = {}
        self._missing_role_warned: set[tuple[int, str]] = set()

    async def load_franchises(self) -> None:
        self.active_sessions = await self.db.games.get_active_game_sessions()
        log.info(
            f"Loaded {len(Config.DEFAULT_GAMES)} configured game rules and "
            f"{len(self.active_sessions)} active game sessions."
        )

    def _get_games(self, member: discord.Member) -> set[str]:
        games: set[str] = set()
        if not member.guild:
            return games

        for activity in member.activities:
            if activity.type == discord.ActivityType.playing and activity.name:
                name = activity.name
                for franchise_key, role_suffix in Config.DEFAULT_GAMES.items():
                    if franchise_key.lower() in name.lower():
                        name = f"{Config.GAME_ROLE_PREFIX}{role_suffix}"
                        break
                games.add(name)
        return games

    @staticmethod
    def _is_role_eligible_game(game: str) -> bool:
        if Config.GAME_ROLE_PREFIX and game.startswith(Config.GAME_ROLE_PREFIX):
            return True
        return game in {f"{Config.GAME_ROLE_PREFIX}{suf}" for suf in Config.DEFAULT_GAMES.values()}

    async def _assign_game_role(self, member: discord.Member, main_id: int, game: str, members: list[discord.Member]) -> bool:
        if not self._is_role_eligible_game(game):
            return False
        role = discord.utils.get(member.guild.roles, name=game)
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

    async def handle_presence_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.bot or not after.guild:
            return

        main_id = Config.get_main_id(after.id)
        before_games = self._get_games(before)
        after_games = self._get_games(after)

        before_spotify = any(a.type == discord.ActivityType.listening and a.name == "Spotify" for a in before.activities)
        after_spotify = any(a.type == discord.ActivityType.listening and a.name == "Spotify" for a in after.activities)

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
            for uid, role_name in inactive:
                member = guild.get_member(uid)
                if not member:
                    continue

                role = discord.utils.get(guild.roles, name=role_name)
                if not role:
                    warn_key = (guild.id, role_name)
                    if warn_key not in self._missing_role_warned:
                        self._missing_role_warned.add(warn_key)
                        log.warning(
                            f"Missing Discord role '{role_name}' in {guild.name} ({guild.id}) during inactive cleanup."
                        )
                    continue
                if role in member.roles:
                    try:
                        await member.remove_roles(role)
                        log.info(
                            f"Removed inactive role {role_name} from {member.name} "
                            f"({Config.INACTIVE_GAME_DAYS} days inactivity)"
                        )
                        await self.db.games.remove_game_activity(uid, guild.id, role_name)
                        await self.db.activity.log_role(uid, guild.id, role_name, action="REMOVED")
                    except discord.Forbidden:
                        log.warning(
                            f"Forbidden: Could not remove inactive game role '{role_name}' from {member.display_name} ({member.id}) in {guild.name}."
                        )
