import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import datetime
import time

from iris.config import Config
from iris.discord.members import get_linked_accounts
from iris.services.voice_rules import VoiceRules, VoiceSession
from iris.utils import ensure_utc, utc_now

_RANK_CACHE_TTL_SECONDS = 30.0
_RANK_CACHE_MAX = 512


@dataclass(frozen=True)
class LeaderboardEntry:
    user_id: int
    points: float
    messages: int = 0
    reactions: int = 0
    voice_minutes: float = 0.0
    media_count: int = 0
    stream_minutes: float = 0.0


@dataclass(frozen=True)
class UserProfileStats:
    user: object
    points: float
    rank: int | None
    message_count: int = 0
    reaction_count: int = 0
    media_count: int = 0
    voice_minutes: float = 0.0
    stream_minutes: float = 0.0
    spotify_minutes: float = 0.0
    last_active: datetime.datetime | None = None
    joined_at: datetime.datetime | None = None


class StatsEngine:
    def __init__(self, db, bot=None):
        self.db = db
        self.bot = bot
        self._rank_cache: OrderedDict[tuple[int, int, int | None], tuple[float, int]] = OrderedDict()

    def _get_cached_rank(self, guild_id: int, user_id: int, days: int | None) -> int | None:
        key = (guild_id, user_id, days)
        entry = self._rank_cache.get(key)
        if entry is None:
            return None
        ts, rank = entry
        if (time.monotonic() - ts) < _RANK_CACHE_TTL_SECONDS:
            self._rank_cache.move_to_end(key)
            return rank
        self._rank_cache.pop(key, None)
        return None

    def _set_cached_rank(self, guild_id: int, user_id: int, days: int | None, rank: int | None) -> None:
        if rank is None:
            return
        key = (guild_id, user_id, days)
        self._rank_cache[key] = (time.monotonic(), rank)
        self._rank_cache.move_to_end(key)
        while len(self._rank_cache) > _RANK_CACHE_MAX:
            self._rank_cache.popitem(last=False)

    def _resolve_voice_tier(self, guild, main_id: int) -> tuple[float, bool]:
        session_key = (guild.id, main_id)
        if self.bot and session_key in self.bot.voice_tracker.active_sessions:
            sess = self.bot.voice_tracker.active_sessions[session_key]
            return sess.multiplier, bool(sess.is_streaming)

        linked_accounts = get_linked_accounts(guild, main_id)
        tier, is_streaming, _ = VoiceRules.get_best_tier(linked_accounts)
        return tier, bool(is_streaming)

    async def get_leaderboard(
        self,
        guild,
        user=None,
        timeframe: str = "alltime",
        live_voice_sessions: dict[tuple[int, int], VoiceSession] | None = None,
    ) -> tuple[list[LeaderboardEntry], UserProfileStats | None]:
        days = {"weekly": 7, "monthly": Config.SOCIAL_STATS_DAYS, "alltime": None}.get(timeframe.lower(), None)
        excluded_ids = list(Config.USER_MAPPING.keys())

        data = await self.db.activity.get_leaderboard_data(
            guild.id,
            days,
            limit=Config.LEADERBOARD_LIMIT,
            excluded_user_ids=excluded_ids or None,
        )
        now_utc = utc_now()

        if excluded_ids:
            excluded_set = set(excluded_ids)
            data = {uid: stats for uid, stats in data.items() if uid not in excluded_set}

        if live_voice_sessions:
            for (sess_guild_id, main_id), sess in live_voice_sessions.items():
                if sess_guild_id != guild.id:
                    continue

                if main_id not in data:
                    data[main_id] = {
                        "messages": 0, "reactions": 0, "voice": 0.0,
                        "points": 0.0, "stream": 0.0, "media": 0,
                    }

                curr_mins = max(0.0, (now_utc - ensure_utc(sess.started_at)).total_seconds() / 60)
                data[main_id]["voice"] += curr_mins
                data[main_id]["points"] += curr_mins * sess.multiplier
                if sess.is_streaming:
                    data[main_id]["stream"] = data[main_id].get("stream", 0.0) + curr_mins

        entries = [
            LeaderboardEntry(
                user_id=uid,
                points=stats["points"],
                messages=stats["messages"],
                reactions=stats["reactions"],
                voice_minutes=stats["voice"],
                media_count=stats.get("media", 0),
                stream_minutes=stats.get("stream", 0.0),
            )
            for uid, stats in data.items()
            if stats["points"] > 0
        ]
        entries.sort(key=lambda e: e.points, reverse=True)
        top_entries = entries[:Config.LEADERBOARD_LIMIT]

        user_profile: UserProfileStats | None = None
        if user:
            user_id = Config.get_main_id(user.id)
            u_raw = await self.db.activity.get_user_data(user_id, guild.id)
            real_last_active = (u_raw.get("last_active") if u_raw else None) or now_utc
            real_spotify = (u_raw.get("spotify_minutes", 0.0) if u_raw else 0.0) or 0.0
            real_joined_at = u_raw.get("joined_at") if u_raw else None

            top_match = next(((i, e) for i, e in enumerate(top_entries, 1) if e.user_id == user_id), None)
            if top_match is not None:
                rank, entry = top_match
                user_profile = UserProfileStats(
                    user=user,
                    points=entry.points,
                    rank=rank,
                    message_count=entry.messages,
                    reaction_count=entry.reactions,
                    media_count=entry.media_count,
                    voice_minutes=entry.voice_minutes,
                    stream_minutes=entry.stream_minutes,
                    spotify_minutes=real_spotify,
                    last_active=real_last_active,
                    joined_at=real_joined_at,
                )
            else:
                user_profile = await self._build_non_top_profile(
                    guild, user, user_id, days, excluded_ids, u_raw, live_voice_sessions, now_utc
                )

        return top_entries, user_profile

    async def _build_non_top_profile(
        self,
        guild,
        user,
        user_id: int,
        days: int | None,
        excluded_ids: list[int],
        u_raw: dict | None,
        live_voice_sessions: dict[tuple[int, int], VoiceSession] | None,
        now_utc: datetime.datetime,
    ) -> UserProfileStats:
        real_last_active = (u_raw.get("last_active") if u_raw else None) or now_utc
        real_spotify = (u_raw.get("spotify_minutes", 0.0) if u_raw else 0.0) or 0.0

        if days:
            cached_rank = self._get_cached_rank(guild.id, user_id, days)
            if cached_rank is not None:
                rank = cached_rank
                u_stats = await self.db.activity.get_user_stats_for_period(user_id, guild.id, days)
            else:
                rank, u_stats = await asyncio.gather(
                    self.db.activity.get_user_rank(user_id, guild.id, days, excluded_user_ids=excluded_ids or None),
                    self.db.activity.get_user_stats_for_period(user_id, guild.id, days),
                )
                self._set_cached_rank(guild.id, user_id, days, rank)
        else:
            if u_raw:
                rank = self._get_cached_rank(guild.id, user_id, None)
                if rank is None:
                    rank = await self.db.activity.get_user_rank(
                        user_id, guild.id, None, excluded_user_ids=excluded_ids or None
                    )
                    self._set_cached_rank(guild.id, user_id, None, rank)
            else:
                rank = None
            if u_raw:
                u_stats = {
                    "messages": u_raw["message_count"],
                    "reactions": u_raw["reaction_count"],
                    "voice": u_raw["voice_minutes"],
                    "points": u_raw["points_total"],
                    "stream": u_raw["stream_minutes"],
                    "media": u_raw["media_count"],
                    "spotify": real_spotify,
                }
            else:
                u_stats = {
                    "messages": 0, "reactions": 0, "voice": 0.0,
                    "points": 0.0, "stream": 0.0, "media": 0, "spotify": 0.0,
                }

        live_points = 0.0
        sess = live_voice_sessions.get((guild.id, user_id)) if live_voice_sessions else None
        if sess:
            curr_mins = max(0.0, (now_utc - ensure_utc(sess.started_at)).total_seconds() / 60)
            live_points = curr_mins * sess.multiplier
            u_stats["voice"] += curr_mins
            if sess.is_streaming:
                u_stats["stream"] += curr_mins

        return UserProfileStats(
            user=user,
            points=u_stats["points"] + live_points,
            rank=rank,
            message_count=u_stats["messages"],
            reaction_count=u_stats["reactions"],
            media_count=u_stats.get("media", 0),
            voice_minutes=u_stats["voice"],
            stream_minutes=u_stats["stream"],
            spotify_minutes=real_spotify if days is None else (u_stats.get("spotify", 0.0) or 0.0),
            last_active=real_last_active,
            joined_at=u_raw.get("joined_at") if u_raw else None,
        )

    async def get_user_profile(
        self,
        guild,
        user,
        timeframe: str = "alltime",
        live_voice_sessions: dict[tuple[int, int], VoiceSession] | None = None,
    ) -> UserProfileStats:
        """Fetch only the caller's profile and rank without scanning the Top 10 leaderboard."""
        days = {"weekly": 7, "monthly": Config.SOCIAL_STATS_DAYS, "alltime": None}.get(timeframe.lower(), None)
        excluded_ids = list(Config.USER_MAPPING.keys())
        user_id = Config.get_main_id(user.id)
        now_utc = utc_now()

        u_raw = await self.db.activity.get_user_data(user_id, guild.id)
        return await self._build_non_top_profile(
            guild, user, user_id, days, excluded_ids, u_raw, live_voice_sessions, now_utc
        )

    async def get_full_profile_bundle(
        self,
        guild,
        user,
        live_voice_sessions: dict[tuple[int, int], VoiceSession] | None = None,
        social_days: int = 30,
        chart_days: int = 7,
    ) -> dict:
        """Load complete /me profile data using a single pooled DB connection."""
        user_id = Config.get_main_id(user.id)
        excluded_ids = list(Config.USER_MAPPING.keys())
        now_utc = utc_now()

        bundle = await self.db.activity.get_user_profile_bundle(
            user_id,
            guild.id,
            social_days=social_days,
            chart_days=chart_days,
            excluded_user_ids=excluded_ids or None,
        )
        if bundle is None:
            u_raw = None
            rank = None
            social = {"top_emoji": None, "top_target": None, "top_channel": None}
            partners = []
            top_games = []
            avg_voice = 0
            monthly_messages = 0
            daily_activity = []
        else:
            u_raw = bundle["u_raw"]
            rank = bundle["rank"]
            self._set_cached_rank(guild.id, user_id, None, rank)
            social = bundle["social"]
            partners = bundle["partners"]
            top_games = bundle["top_games"]
            avg_voice = bundle["avg_voice"]
            monthly_messages = bundle["monthly_messages"]
            daily_activity = list(bundle["daily_activity"])

        live_points = 0.0
        live_voice = 0.0
        live_stream = 0.0
        sess = live_voice_sessions.get((guild.id, user_id)) if live_voice_sessions else None
        if sess:
            curr_mins = max(0.0, (now_utc - ensure_utc(sess.started_at)).total_seconds() / 60)
            live_voice = curr_mins
            live_points = curr_mins * sess.multiplier
            if sess.is_streaming:
                live_stream = curr_mins
            if daily_activity:
                d_val, d_pts, d_v = daily_activity[-1]
                daily_activity[-1] = (d_val, d_pts + live_points, d_v + live_voice)

        profile = UserProfileStats(
            user=user,
            points=(u_raw["points_total"] if u_raw else 0.0) + live_points,
            rank=rank,
            message_count=u_raw["message_count"] if u_raw else 0,
            reaction_count=u_raw["reaction_count"] if u_raw else 0,
            media_count=u_raw.get("media_count", 0) if u_raw else 0,
            voice_minutes=(u_raw["voice_minutes"] if u_raw else 0.0) + live_voice,
            stream_minutes=(u_raw["stream_minutes"] if u_raw else 0.0) + live_stream,
            spotify_minutes=(u_raw.get("spotify_minutes", 0.0) if u_raw else 0.0) or 0.0,
            last_active=(u_raw.get("last_active") if u_raw else None) or now_utc,
            joined_at=u_raw.get("joined_at") if u_raw else None,
        )
        return {
            "profile": profile,
            "social": social,
            "partners": partners,
            "top_games": top_games,
            "avg_voice": avg_voice,
            "monthly_messages": monthly_messages,
            "daily_activity": daily_activity,
        }
