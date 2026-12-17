import asyncio
import datetime
import time
from collections import OrderedDict
from dataclasses import dataclass

from iris.config import Config
from iris.config.logging import log
from iris.services.voice_rules import VoiceSession
from iris.utils import ensure_utc, utc_now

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

    def _get_cached_leaderboard(self, guild_id: int, days: int | None, limit: int) -> dict[int, dict] | None:
        key = (guild_id, days, limit, self.db.get_epoch("activity", guild_id))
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
        key = (guild_id, days, limit, self.db.get_epoch("activity", guild_id))
        self._leaderboard_cache[key] = (time.monotonic(), {uid: dict(stats) for uid, stats in data.items()})
        self._leaderboard_cache.move_to_end(key)
        while len(self._leaderboard_cache) > _LEADERBOARD_CACHE_MAX:
            self._leaderboard_cache.popitem(last=False)

    async def _flush_buffered_activity(self) -> bool:
        if self.bot is None:
            return True
        buf = self.bot.activity_tracker.buffer
        if buf.has_pending:
            return await buf.flush()
        return True

    async def _flush_buffered_activity_for_user(self, user_id: int, guild_id: int) -> bool:
        if self.bot is None:
            return True
        buf = self.bot.activity_tracker.buffer
        if buf.has_pending_for_user(user_id, guild_id):
            return await buf.flush()
        return True

    def _apply_pending_activity(self, guild_id: int, days: int | None, data: dict[int, dict]) -> None:
        if self.bot is None:
            return
        self.bot.activity_tracker.buffer.apply_to_leaderboard_data(guild_id, days, data)

    @staticmethod
    def _live_voice_deltas(
        sess: VoiceSession | None,
        now_utc: datetime.datetime,
    ) -> tuple[float, float, float]:
        """Return (voice_minutes, points, stream_minutes) accrued so far for an active voice session."""
        if sess is None:
            return 0.0, 0.0, 0.0
        curr_mins = max(0.0, (now_utc - ensure_utc(sess.started_at)).total_seconds() / 60)
        return curr_mins, curr_mins * sess.multiplier, (curr_mins if sess.is_streaming else 0.0)

    def _get_cached_rank(self, guild_id: int, user_id: int, days: int | None) -> int | None:
        key = (guild_id, user_id, days, self.db.get_epoch("activity", guild_id))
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
        key = (guild_id, user_id, days, self.db.get_epoch("activity", guild_id))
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
        flushed_ok = True
        if user is not None:
            flushed_ok = await self._flush_buffered_activity()
            if not flushed_ok:
                log.warning(
                    f"Activity buffer flush failed before leaderboard/profile query "
                    f"(guild={guild.id}, user={user.id}, timeframe={timeframe}); merging in-memory increments."
                )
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
            data = await self.db.stats.get_leaderboard_data(
                guild.id,
                days,
                limit=fetch_limit,
                excluded_user_ids=excluded_ids or None,
            )
            self._set_cached_leaderboard(guild.id, days, fetch_limit, data)
        else:
            log.debug(f"Leaderboard cache HIT: guild={guild.id}, days={days}, limit={fetch_limit}")
        if excluded_ids:
            excluded_set = set(excluded_ids)
            data = {uid: stats for uid, stats in data.items() if uid not in excluded_set}
        else:
            excluded_set = set()

        extra_uids: set[int] = set()
        if user is None and self.bot is not None:
            extra_uids.update(self.bot.activity_tracker.buffer.get_pending_user_ids(guild.id, days))
        if live_voice_sessions:
            extra_uids.update(
                main_id for (sess_gid, main_id) in live_voice_sessions if sess_gid == guild.id
            )
        missing_uids = [uid for uid in extra_uids if uid not in data and uid not in excluded_set]
        if missing_uids:
            extra_rows = await self.db.stats.get_leaderboard_users_data(guild.id, missing_uids, days=days)
            for uid, stats in extra_rows.items():
                data[uid] = dict(stats)

        if user is None or not flushed_ok:
            self._apply_pending_activity(guild.id, days, data)

        now_utc = utc_now()

        if live_voice_sessions:
            for (sess_guild_id, main_id), sess in live_voice_sessions.items():
                if sess_guild_id != guild.id:
                    continue

                if main_id not in data:
                    data[main_id] = {
                        "messages": 0, "reactions": 0, "voice": 0.0,
                        "points": 0.0, "stream": 0.0, "media": 0,
                    }

                live_voice, live_points, live_stream = self._live_voice_deltas(sess, now_utc)
                data[main_id]["voice"] += live_voice
                data[main_id]["points"] += live_points
                data[main_id]["stream"] += live_stream

        entries = [
            LeaderboardEntry(
                user_id=uid,
                points=stats["points"],
                messages=stats["messages"],
                reactions=stats["reactions"],
                voice_minutes=stats["voice"],
                media_count=stats["media"],
                stream_minutes=stats["stream"],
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
            real_last_active = u_raw.get("last_active") if u_raw else None
            real_spotify = (u_raw.get("spotify_minutes", 0.0) if u_raw else 0.0) or 0.0
            real_joined_at = u_raw.get("joined_at") if u_raw else None

            top_match = next(((i, e) for i, e in enumerate(top_entries, 1) if e.user_id == user_id), None)
            if top_match is not None:
                rank, entry = top_match
                if real_last_active is None and live_voice_sessions and (guild.id, user_id) in live_voice_sessions:
                    real_last_active = now_utc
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
        real_last_active = u_raw["last_active"] if u_raw else None
        real_spotify = (u_raw["spotify_minutes"] or 0.0) if u_raw else 0.0
        rank: int | None

        if days is not None:
            if days <= 0:
                raise ValueError(f"days must be positive, got {days!r}")
            cached_rank = self._get_cached_rank(guild.id, user_id, days)
            if cached_rank is not None:
                log.debug(f"Rank cache HIT: guild={guild.id}, user={user_id}, days={days}")
                rank = cached_rank
                u_stats = await self.db.stats.get_user_stats_for_period(user_id, guild.id, days)
            else:
                log.debug(f"Rank cache MISS: guild={guild.id}, user={user_id}, days={days}")
                rank, u_stats = await asyncio.gather(
                    self.db.stats.get_user_rank(user_id, guild.id, days, excluded_user_ids=excluded_ids or None),
                    self.db.stats.get_user_stats_for_period(user_id, guild.id, days),
                )
                self._set_cached_rank(guild.id, user_id, days, rank)
        else:
            if u_raw:
                rank = self._get_cached_rank(guild.id, user_id, None)
                if rank is None:
                    log.debug(f"Rank cache MISS: guild={guild.id}, user={user_id}, days=None")
                    rank = await self.db.stats.get_user_rank(
                        user_id, guild.id, None, excluded_user_ids=excluded_ids or None
                    )
                    self._set_cached_rank(guild.id, user_id, None, rank)
                else:
                    log.debug(f"Rank cache HIT: guild={guild.id}, user={user_id}, days=None")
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

        sess = live_voice_sessions.get((guild.id, user_id)) if live_voice_sessions else None
        live_voice, live_points, live_stream = self._live_voice_deltas(sess, now_utc)
        u_stats["voice"] += live_voice
        u_stats["stream"] += live_stream

        return UserProfileStats(
            user=user,
            points=u_stats["points"] + live_points,
            rank=rank,
            message_count=int(u_stats["messages"] or 0),
            reaction_count=int(u_stats["reactions"] or 0),
            media_count=int(u_stats["media"] or 0),
            voice_minutes=u_stats["voice"],
            stream_minutes=u_stats["stream"],
            spotify_minutes=real_spotify if days is None else (u_stats.get("spotify", 0.0) or 0.0),
            last_active=real_last_active,
            joined_at=u_raw["joined_at"] if u_raw else None,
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
        if social_days <= 0 or chart_days <= 0:
            raise ValueError(f"social_days and chart_days must be positive, got {(social_days, chart_days)!r}")
        user_id = Config.get_main_id(user.id)
        flushed_ok = await self._flush_buffered_activity_for_user(user_id, guild.id)
        if not flushed_ok:
            log.warning(
                f"Activity buffer flush failed before /me profile bundle query "
                f"(guild={guild.id}, user={user_id}); merging in-memory pending activity."
            )
        excluded_ids = list(Config.USER_MAPPING.keys())

        now_utc = utc_now()

        cached_rank = self._get_cached_rank(guild.id, user_id, None)
        log.debug(
            f"Profile bundle rank cache {'HIT' if cached_rank is not None else 'MISS'}: "
            f"guild={guild.id}, user={user_id}"
        )
        bundle = await self.db.stats.get_user_profile_bundle(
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

        sess = live_voice_sessions.get((guild.id, user_id)) if live_voice_sessions else None
        live_voice, live_points, live_stream = self._live_voice_deltas(sess, now_utc)
        if sess:
            today_d = now_utc.date()
            if daily_activity and daily_activity[-1][0] == today_d:
                d_val, d_pts, d_v = daily_activity[-1]
                daily_activity[-1] = (d_val, d_pts + live_points, d_v + live_voice)
            else:
                daily_activity.append((today_d, live_points, live_voice))

        pending_points = 0.0
        pending_msgs = 0
        pending_rx = 0
        pending_media = 0
        pending_last_active = None
        if not flushed_ok and self.bot is not None:
            buf = self.bot.activity_tracker.buffer
            pu = buf.user_updates.get((user_id, guild.id))
            if pu is not None:
                pending_points = pu.points
                pending_msgs = pu.messages
                pending_rx = pu.reactions
                pending_media = pu.media_count
                pending_last_active = pu.last_active
            chart_cutoff_d = now_utc.date() - datetime.timedelta(days=chart_days)
            daily_map: dict[datetime.date, tuple[float, float]] = {
                d: (pts, v) for d, pts, v in daily_activity
            }
            for pd in buf.daily_updates.values():
                if pd.user_id == user_id and pd.guild_id == guild.id and pd.date >= chart_cutoff_d:
                    prev_pts, prev_v = daily_map.get(pd.date, (0.0, 0.0))
                    daily_map[pd.date] = (prev_pts + pd.points, prev_v)
                    if pd.date >= (now_utc.date() - datetime.timedelta(days=social_days)):
                        monthly_messages += pd.messages
            if daily_map:
                daily_activity = [(d, pv[0], pv[1]) for d, pv in sorted(daily_map.items())]

        last_active = (u_raw["last_active"] if u_raw else None) or pending_last_active or (now_utc if sess else None)
        profile = UserProfileStats(
            user=user,
            points=(u_raw["points_total"] if u_raw else 0.0) + live_points + pending_points,
            rank=rank,
            message_count=(u_raw["message_count"] if u_raw else 0) + pending_msgs,
            reaction_count=(u_raw["reaction_count"] if u_raw else 0) + pending_rx,
            media_count=(u_raw["media_count"] if u_raw else 0) + pending_media,
            voice_minutes=(u_raw["voice_minutes"] if u_raw else 0.0) + live_voice,
            stream_minutes=(u_raw["stream_minutes"] if u_raw else 0.0) + live_stream,
            spotify_minutes=((u_raw["spotify_minutes"] or 0.0) if u_raw else 0.0),
            last_active=last_active,
            joined_at=u_raw["joined_at"] if u_raw else None,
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
