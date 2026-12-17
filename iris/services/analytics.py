"""Server analytics chart caching and data aggregation service."""

import time
from collections import OrderedDict

import discord

from iris.config import Config, Messages, log
from iris.rendering.charts import draw_peak_heatmap, draw_voice_usage_bars, render_chart_async

_ANALYSIS_CACHE_TTL_SECONDS = 120.0
_ANALYSIS_CACHE_MAX = 32

ANALYSIS_TYPES = ("peak", "voice", "dedication", "text_channels")


class UnknownAnalysisTypeError(ValueError):
    """Raised when an unsupported server-analysis chart type is requested."""


class AnalyticsService:
    """Fetches server analytics datasets, renders charts, and caches rendered PNGs."""

    def __init__(self, db):
        self.db = db
        self._analysis_cache: OrderedDict[tuple[int, str, int | None, int, str], tuple[float, bytes, str]] = OrderedDict()

    def _epoch_for_chart(self, guild_id: int, chart_type: str) -> int:
        if chart_type in ("voice", "dedication"):
            return self.db.get_epoch("voice", guild_id)
        if chart_type == "text_channels":
            return self.db.get_epoch("activity", guild_id)
        return self.db.get_epoch("archive", guild_id)

    def _get_cached_analysis(self, guild_id: int, chart_type: str, days: int | None) -> tuple[bytes, str] | None:
        epoch = self._epoch_for_chart(guild_id, chart_type)
        key = (guild_id, chart_type, days, epoch, Config.LANGUAGE)
        entry = self._analysis_cache.get(key)
        if entry is None:
            return None
        ts, png_bytes, fname = entry
        if (time.monotonic() - ts) < _ANALYSIS_CACHE_TTL_SECONDS:
            self._analysis_cache.move_to_end(key)
            return png_bytes, fname
        self._analysis_cache.pop(key, None)
        return None

    def _store_cached_analysis(
        self, guild_id: int, chart_type: str, days: int | None, png_bytes: bytes, fname: str
    ) -> None:
        epoch = self._epoch_for_chart(guild_id, chart_type)
        key = (guild_id, chart_type, days, epoch, Config.LANGUAGE)
        self._analysis_cache[key] = (time.monotonic(), png_bytes, fname)
        self._analysis_cache.move_to_end(key)
        while len(self._analysis_cache) > _ANALYSIS_CACHE_MAX:
            self._analysis_cache.popitem(last=False)

    @staticmethod
    def parse_timeframe(timeframe: str) -> tuple[int | None, str]:
        if timeframe == "alltime":
            return None, "alltime"
        days = int(timeframe)
        if days <= 0:
            raise ValueError(f"Analytics timeframe days must be positive, got {timeframe!r}")
        return days, f"{days}d"

    async def get_analysis_chart(
        self,
        guild: discord.Guild,
        chart_type: str,
        timeframe: str,
    ) -> tuple[bytes, str] | None:
        """Return (png_bytes, filename) for the requested chart, or None if there is no data."""
        if chart_type not in ANALYSIS_TYPES:
            raise UnknownAnalysisTypeError(chart_type)

        guild_id = guild.id
        days, tf_name = self.parse_timeframe(timeframe)

        cached = self._get_cached_analysis(guild_id, chart_type, days)
        if cached is not None:
            log.debug(f"/server-analysis cache HIT: guild={guild_id}, type={chart_type}, days={days}")
            return cached
        log.debug(f"/server-analysis cache MISS: guild={guild_id}, type={chart_type}, days={days}")

        if chart_type == "peak":
            data = await self.db.analytics.get_peak_activity_raw(guild_id, days)
            if not data:
                log.debug(f"/server-analysis returned no DB rows: guild={guild_id}, type={chart_type}, days={days}")
                return None

            day_names = [getattr(Messages, f"DAY_{i}") for i in range(7)]
            buf = await render_chart_async(
                draw_peak_heatmap,
                data,
                Messages.CHART_PEAK_TITLE.format(tf=tf_name),
                Messages.CHART_X_HOUR,
                Messages.CHART_Y_DAY,
                day_names,
                cbar_label=Messages.VIS_EVENTS,
                use_cache=False,
            )
            if buf is None:
                log.warning(f"/server-analysis chart renderer returned None: guild={guild_id}, type={chart_type}, days={days}")
                return None
            png_bytes = buf.getvalue()
            fname = "peak_heatmap.png"
            self._store_cached_analysis(guild_id, chart_type, days, png_bytes, fname)
            return png_bytes, fname

        def _chan_name(cid: int, prefix: str = "") -> str:
            ch = guild.get_channel(cid)
            return f"{prefix}{ch.name}" if ch else (f"#{cid}" if prefix else Messages.UNKNOWN_CHANNEL.format(id=cid))

        def _member_name(uid: int) -> str:
            m = guild.get_member(uid)
            return m.display_name if m else Messages.LB_UNKNOWN_USER.format(id=uid)

        bar_specs = {
            "voice": (
                self.db.analytics.get_voice_usage_raw,
                lambda cid, mins: (_chan_name(cid), mins),
                Messages.CHART_VOICE_TITLE.format(tf=tf_name),
                Messages.CHART_Y_MINUTES,
                Messages.FIELD_CHANNEL,
                "voice_bars.png",
                Messages.VIS_MIN_SUFFIX,
            ),
            "dedication": (
                self.db.analytics.get_top_average_voice_duration,
                lambda uid, avg_mins: (_member_name(uid), avg_mins),
                Messages.CHART_DEDICATION_TITLE.format(tf=tf_name),
                Messages.CHART_X_MIN_SESSION,
                Messages.FIELD_NAME,
                "dedication_bars.png",
                Messages.VIS_MIN_SUFFIX,
            ),
            "text_channels": (
                self.db.analytics.get_channel_activity_raw,
                lambda cid, total: (_chan_name(cid, prefix="#"), total),
                Messages.CHART_CHANNEL_TITLE.format(tf=tf_name),
                Messages.CHART_Y_MESSAGES,
                Messages.FIELD_CHANNEL,
                "channel_bars.png",
                "",
            ),
        }

        fetcher, mapper, title, x_lbl, y_lbl, fname, suffix = bar_specs[chart_type]
        raw_data = await fetcher(guild_id, days)
        if not raw_data:
            log.debug(f"/server-analysis returned no DB rows: guild={guild_id}, type={chart_type}, days={days}")
            return None

        buf = await render_chart_async(
            draw_voice_usage_bars,
            [mapper(k, v) for k, v in raw_data],
            title,
            x_lbl,
            y_lbl,
            min_suffix=suffix,
            use_cache=False,
        )
        if buf is None:
            log.warning(f"/server-analysis chart renderer returned None: guild={guild_id}, type={chart_type}, days={days}")
            return None
        png_bytes = buf.getvalue()
        self._store_cached_analysis(guild_id, chart_type, days, png_bytes, fname)
        return png_bytes, fname

