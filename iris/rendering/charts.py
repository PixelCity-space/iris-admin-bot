import asyncio
import datetime
import io
import threading
from collections import OrderedDict

import matplotlib

matplotlib.use("Agg")
from matplotlib import colormaps
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from iris.config import log

_CHART_CACHE_MAX = 32
_CHART_CACHE: OrderedDict[tuple, bytes] = OrderedDict()
_CHART_CACHE_LOCK = threading.Lock()


def _get_cached_chart(cache_key: tuple) -> io.BytesIO | None:
    with _CHART_CACHE_LOCK:
        png_bytes = _CHART_CACHE.get(cache_key)
        if png_bytes is None:
            return None
        _CHART_CACHE.move_to_end(cache_key)
        return io.BytesIO(png_bytes)


def _store_cached_chart(cache_key: tuple, buf: io.BytesIO) -> io.BytesIO:
    png_bytes = buf.getvalue()
    with _CHART_CACHE_LOCK:
        _CHART_CACHE[cache_key] = png_bytes
        _CHART_CACHE.move_to_end(cache_key)
        while len(_CHART_CACHE) > _CHART_CACHE_MAX:
            _CHART_CACHE.popitem(last=False)
    buf.seek(0)
    return buf


def _figure_to_bytes(fig: Figure, dpi: int = 150, **savefig_kwargs) -> io.BytesIO:
    """Render an OO Matplotlib Figure to an in-memory PNG BytesIO without touching global pyplot state."""
    FigureCanvasAgg(fig)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, **savefig_kwargs)
    fig.clear()
    buf.seek(0)
    return buf


def draw_peak_heatmap(
    data,
    title,
    x_label,
    y_label,
    day_names,
    cbar_label="Events",
    *,
    use_cache: bool = True,
) -> io.BytesIO:
    norm_data = tuple((int(day), int(hour), int(count)) for day, hour, count in data)
    cache_key = ("peak", norm_data, title, x_label, y_label, tuple(day_names), cbar_label)
    if use_cache:
        cached = _get_cached_chart(cache_key)
        if cached is not None:
            return cached

    log.info("Generating peak heatmap")
    grid = [[0] * 24 for _ in range(7)]
    for day, hour, count in data:
        d_idx = int(day)
        h_idx = int(hour)
        if not (0 <= d_idx < 7 and 0 <= h_idx < 24):
            raise ValueError(f"Out-of-range heatmap coordinate: day={d_idx}, hour={h_idx}")
        grid[d_idx][h_idx] += int(count)

    max_count = max(v for row in grid for v in row)
    if max_count > 0:
        grid = [[round(v / max_count * 100) for v in row] for row in grid]

    mon_sun_indices = [1, 2, 3, 4, 5, 6, 0]
    matrix = [grid[i] for i in mon_sun_indices]
    y_labels = [day_names[i] for i in mon_sun_indices]

    fig = Figure(figsize=(14, 7), layout="constrained")
    ax = fig.add_subplot(111)
    im = ax.imshow(matrix, cmap="magma", aspect="auto", vmin=0, vmax=100 if max_count > 0 else 1)
    fig.colorbar(im, ax=ax, label=cbar_label)

    threshold = (100 if max_count > 0 else 1) * 0.6
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            ax.text(
                c,
                r,
                str(val),
                ha="center",
                va="center",
                fontsize=8,
                color="black" if val > threshold else "white",
            )

    ax.set_xticks(range(24))
    ax.set_yticks(range(7), labels=y_labels, parse_math=False)
    ax.grid(False)
    ax.set_title(title, fontsize=16, pad=20, parse_math=False)
    ax.set_xlabel(x_label, fontsize=12, parse_math=False)
    ax.set_ylabel(y_label, fontsize=12, parse_math=False)

    buf = _figure_to_bytes(fig, dpi=120)
    return _store_cached_chart(cache_key, buf) if use_cache else buf


def draw_voice_usage_bars(
    data,
    title,
    x_label,
    y_label,
    min_suffix="m",
    *,
    use_cache: bool = True,
) -> io.BytesIO | None:
    if not data:
        return None

    sorted_data = sorted(data, key=lambda row: float(row[1]), reverse=True)
    norm_data = tuple((str(row[0]), round(float(row[1]), 4)) for row in sorted_data)
    cache_key = ("bars", norm_data, title, x_label, y_label, min_suffix)
    if use_cache:
        cached = _get_cached_chart(cache_key)
        if cached is not None:
            return cached

    log.info("Generating voice usage bars")
    channels = [row[0] for row in norm_data]
    minutes = [row[1] for row in norm_data]

    cmap = colormaps["viridis"]
    count = len(channels)
    colors = [cmap(0.15 + 0.7 * (i / max(1, count - 1))) for i in range(count)]

    fig = Figure(figsize=(12, 6), layout="constrained")
    ax = fig.add_subplot(111)
    y_positions = list(range(len(channels)))
    bars = ax.barh(y_positions, minutes, color=colors)
    ax.set_yticks(y_positions, labels=channels, parse_math=False)
    ax.invert_yaxis()

    max_val = max(minutes) if minutes else 0.0
    label_offset = max(0.05, max_val * 0.015) if max_val < 10 else max(1.0, max_val * 0.015)
    for bar in bars:
        width = bar.get_width()
        val_str = f"{width:.1f}" if 0 < width < 1 else f"{int(width)}"
        ax.text(
            width + label_offset,
            bar.get_y() + bar.get_height() / 2,
            f"{val_str}{min_suffix}",
            ha="left",
            va="center",
            parse_math=False,
        )

    if max_val > 0:
        ax.set_xlim(0, max(max_val * 1.15, max_val + label_offset * 6, 1.0))

    ax.grid(axis="x", alpha=0.3, linestyle=":")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.set_title(title, fontsize=16, pad=20, parse_math=False)
    ax.set_xlabel(x_label, fontsize=12, parse_math=False)
    ax.set_ylabel(y_label, fontsize=12, parse_math=False)

    buf = _figure_to_bytes(fig, dpi=120)
    return _store_cached_chart(cache_key, buf) if use_cache else buf


def draw_user_activity_chart(
    data,
    title,
    points_label="Points",
    voice_label="Voice Mins",
    y_points_label="Activity Points",
    y_voice_label="Voice Minutes",
) -> io.BytesIO | None:
    if not data:
        return None

    formatted_dates: list[str] = []
    for d, _, _ in data:
        if isinstance(d, (datetime.date, datetime.datetime)):
            formatted_dates.append(d.strftime("%m-%d"))
        elif isinstance(d, str):
            formatted_dates.append(datetime.date.fromisoformat(d[:10]).strftime("%m-%d"))
        else:
            raise TypeError(f"Expected date, datetime, or ISO date string for chart label, got {type(d).__name__}: {d!r}")
    dates = tuple(formatted_dates)
    points = tuple(round(float(p or 0)) for _, p, _ in data)
    voice = tuple(round(float(v or 0)) for _, _, v in data)
    cache_key = ("user_activity", dates, points, voice, title, points_label, voice_label, y_points_label, y_voice_label)
    cached = _get_cached_chart(cache_key)
    if cached is not None:
        return cached

    fig = Figure(figsize=(10, 4), layout="constrained")
    ax1 = fig.add_subplot(111)

    color_points = "#3498db"
    ax1.plot(dates, points, marker="o", color=color_points, linewidth=2.5, label=points_label)
    ax1.fill_between(dates, points, color=color_points, alpha=0.1)

    ax2 = ax1.twinx()
    color_voice = "#f1c40f"
    ax2.plot(dates, voice, marker="s", color=color_voice, linewidth=1.5, linestyle="--", label=voice_label)

    ax1.set_title(title, fontsize=14, pad=15, parse_math=False)
    ax1.set_ylabel(y_points_label, color=color_points, fontsize=10, parse_math=False)
    ax2.set_ylabel(y_voice_label, color=color_voice, fontsize=10, parse_math=False)

    ax1.grid(True, alpha=0.3, linestyle=":")
    ax1.legend(loc="upper left")
    ax2.legend(loc="upper right")

    ax1.spines["top"].set_visible(False)
    ax2.spines["top"].set_visible(False)

    return _store_cached_chart(
        cache_key, _figure_to_bytes(fig, dpi=120, transparent=False, facecolor="white")
    )


async def render_chart_async(func, *args, **kwargs) -> io.BytesIO | None:
    return await asyncio.to_thread(func, *args, **kwargs)
