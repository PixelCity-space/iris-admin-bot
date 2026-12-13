import asyncio
import datetime
import time
from collections import OrderedDict
from dataclasses import dataclass

from iris.config import Config
from iris.config.logging import log
from iris.services.voice_rules import VoiceSession
from iris.utils import ensure_utc, utc_now, utc_today

_RANK_CACHE_TTL_SECONDS = 30.0
_RANK_CACHE_MAX = 512
_LEADERBOARD_CACHE_TTL_SECONDS = 30.0
_LEADERBOARD_CACHE_MAX = 64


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
        self._rank_cache: OrderedDict[tuple[int, int, int | None, int], tuple[float, int]] = OrderedDict()
        self._leaderboard_cache: OrderedDict[tuple[int, int | None, int, int], tuple[float, dict[int, dict]]] = OrderedDict()

    def _get_activity_epoch(self, guild_id: int) -> int:
        return self.db.get_activity_epoch(guild_id)

    def _get_cached_leaderboard(self, guild_id: int, days: int | None, limit: int) -> dict[int, dict] | None:
        key = (guild_id, days, limit, self._get_activity_epoch(guild_id))
        entry = self._leaderboard_cache.get(key)
        if entry is None:
            return None
        ts, data = entry
        if (time.monotonic() - ts) < _LEADERBOARD_CACHE_TTL_SECONDS:
            self._leaderboard_cache.move_to_end(key)
            return {uid: dict(stats) for uid, stats in data.items()}
        self._leaderboard_cache.pop(key, None)
        return None

    def _set_cached_leaderboard(self, guild_id: int, days: int | None, limit: int, data: dict[int, dict]) -> None:
        key = (guild_id, days, limit, self._get_activity_epoch(guild_id))
        self._leaderboard_cache[key] = (time.monotonic(), {uid: dict(stats) for uid, stats in data.items()})
        self._leaderboard_cache.move_to_end(key)
        while len(self._leaderboard_cache) > _LEADERBOARD_CACHE_MAX:
            self._leaderboard_cache.popitem(last=False)

    async def _flush_buffered_activity(self) -> None:
        if self.bot is None:
            return
        tracker = self.bot.activity_tracker
        if tracker.has_pending_activity:
            await tracker.flush_pending_activity()

    def _apply_pending_activity(self, guild_id: int, days: int | None, data: dict[int, dict]) -> None:
        if self.bot is None:
            return
        tracker = self.bot.activity_tracker
        if days is None:
            pending_iter = tracker._pending_user_updates.values()
            for uid, gid, _ts, _joined, msg_inc, rx_inc, media_inc, pts_inc in pending_iter:
                if gid != guild_id:
                    continue
                bucket = data.setdefault(
                    uid,
                    {"messages": 0, "reactions": 0, "voice": 0.0, "points": 0.0, "stream": 0.0, "media": 0},
                )
                bucket["messages"] += msg_inc
                bucket["reactions"] += rx_inc
                bucket["media"] = bucket.get("media", 0) + media_inc
                bucket["points"] += pts_inc
        else:
            cutoff = utc_today() - datetime.timedelta(days=days)
            for uid, gid, _cid, d_date, msg_inc, rx_inc, media_inc, pts_inc in tracker._pending_daily_updates.values():
                if gid != guild_id or d_date < cutoff:
                    continue
                bucket = data.setdefault(
                    uid,
                    {"messages": 0, "reactions": 0, "voice": 0.0, "points": 0.0, "stream": 0.0, "media": 0},
                )
                bucket["messages"] += msg_inc
                bucket["reactions"] += rx_inc
                bucket["media"] = bucket.get("media", 0) + media_inc
                bucket["points"] += pts_inc

    def _get_cached_rank(self, guild_id: int, user_id: int, days: int | None) -> int | None:
        key = (guild_id, user_id, days, self._get_activity_epoch(guild_id))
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
        key = (guild_id, user_id, days, self._get_activity_epoch(guild_id))
        self._rank_cache[key] = (time.monotonic(), rank)
        self._rank_cache.move_to_end(key)
        while len(self._rank_cache) > _RANK_CACHE_MAX:
            self._rank_cache.popitem(last=False)

    async def get_leaderboard(
        self,
        guild,
        user=None,
        timeframe: str = "alltime",
        live_voice_sessions: dict[tuple[int, int], VoiceSession] | None = None,
    ) -> tuple[list[LeaderboardEntry], UserProfileStats | None]:
        if user is not None:
            await self._flush_buffered_activity()
        tf = timeframe.lower()
        if tf == "weekly":
            days = 7
        elif tf == "monthly":
            days = Config.SOCIAL_STATS_DAYS
        elif tf == "alltime":
            days = None
        else:
            raise ValueError(f"Unsupported leaderboard timeframe: {timeframe!r}")
        excluded_ids = list(Config.USER_MAPPING.keys())

        live_guild_count = (
            sum(1 for (sess_gid, _mid) in live_voice_sessions if sess_gid == guild.id)
            if live_voice_sessions
            else 0
        )
        fetch_limit = Config.LEADERBOARD_LIMIT + max(25, live_guild_count)

        data = self._get_cached_leaderboard(guild.id, days, fetch_limit)
        if data is None:
            log.debug(f"Leaderboard cache MISS: guild={guild.id}, days={days}, limit={fetch_limit}")
            data = await self.db.activity.get_leaderboard_data(
                guild.id,
                days,
                limit=fetch_limit,
                excluded_user_ids=excluded_ids or None,
            )
            self._set_cached_leaderboard(guild.id, days, fetch_limit, data)
        else:
            log.debug(f"Leaderboard cache HIT: guild={guild.id}, days={days}, limit={fetch_limit}")
        if user is None:
            self._apply_pending_activity(guild.id, days, data)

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
        rank: int | None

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
            message_count=int(u_stats["messages"] or 0),
            reaction_count=int(u_stats["reactions"] or 0),
            media_count=int(u_stats.get("media", 0) or 0),
            voice_minutes=u_stats["voice"],
            stream_minutes=u_stats["stream"],
            spotify_minutes=real_spotify if days is None else (u_stats.get("spotify", 0.0) or 0.0),
            last_active=real_last_active,
            joined_at=u_raw.get("joined_at") if u_raw else None,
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
        await self._flush_buffered_activity()
        user_id = Config.get_main_id(user.id)
        excluded_ids = list(Config.USER_MAPPING.keys())

        now_utc = utc_now()

        cached_rank = self._get_cached_rank(guild.id, user_id, None)
        bundle = await self.db.activity.get_user_profile_bundle(
            user_id,
            guild.id,
            social_days=social_days,
            chart_days=chart_days,
            excluded_user_ids=excluded_ids or None,
            include_rank=(cached_rank is None),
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
            if cached_rank is not None:
                rank = cached_rank
            else:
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
