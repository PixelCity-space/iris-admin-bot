import asyncio
import io

import matplotlib

matplotlib.use("Agg")
from matplotlib import colormaps
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from iris.config import log


def _figure_to_bytes(fig: Figure, dpi: int = 150, **savefig_kwargs) -> io.BytesIO:
    """Render an OO Matplotlib Figure to an in-memory PNG BytesIO without touching global pyplot state."""
    FigureCanvasAgg(fig)
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png", dpi=dpi, **savefig_kwargs)
    fig.clear()
    buf.seek(0)
    return buf


def draw_peak_heatmap(data, title, x_label, y_label, day_names, cbar_label="Events") -> io.BytesIO:
    log.info("Generating peak heatmap")
    grid = [[0] * 24 for _ in range(7)]
    for day, hour, count in data:
        d_idx = int(day)
        h_idx = int(hour)
        if 0 <= d_idx < 7 and 0 <= h_idx < 24:
            grid[d_idx][h_idx] += int(count)

    max_count = max(v for row in grid for v in row)
    if max_count > 0:
        grid = [[round(v / max_count * 100) for v in row] for row in grid]

    mon_sun_indices = [1, 2, 3, 4, 5, 6, 0]
    matrix = [grid[i] for i in mon_sun_indices]
    y_labels = [day_names[i] for i in mon_sun_indices]

    fig = Figure(figsize=(14, 7))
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
    ax.set_yticks(range(7), labels=y_labels)
    ax.grid(False)
    ax.set_title(title, fontsize=16, pad=20)
    ax.set_xlabel(x_label, fontsize=12)
    ax.set_ylabel(y_label, fontsize=12)

    return _figure_to_bytes(fig, dpi=150)


def draw_voice_usage_bars(data, title, x_label, y_label, min_suffix="m") -> io.BytesIO | None:
    if not data:
        return None

    log.info("Generating voice usage bars")
    sorted_data = sorted(data, key=lambda row: float(row[1]), reverse=True)
    channels = [str(row[0]) for row in sorted_data]
    minutes = [float(row[1]) for row in sorted_data]

    cmap = colormaps["viridis"]
    count = len(channels)
    colors = [cmap(0.15 + 0.7 * (i / max(1, count - 1))) for i in range(count)]

    fig = Figure(figsize=(12, 6))
    ax = fig.add_subplot(111)
    bars = ax.barh(channels, minutes, color=colors)
    ax.invert_yaxis()

    for bar in bars:
        width = bar.get_width()
        ax.text(
            width + max(1.0, max(minutes) * 0.015),
            bar.get_y() + bar.get_height() / 2,
            f"{int(width)}{min_suffix}",
            ha="left",
            va="center",
        )

    max_val = max(minutes) if minutes else 0.0
    if max_val > 0:
        ax.set_xlim(0, max_val * 1.15)

    ax.grid(axis="x", alpha=0.3, linestyle=":")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.set_title(title, fontsize=16, pad=20)
    ax.set_xlabel(x_label, fontsize=12)
    ax.set_ylabel(y_label, fontsize=12)

    return _figure_to_bytes(fig, dpi=150)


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

    dates = [d.strftime("%m-%d") if hasattr(d, "strftime") else str(d)[5:10] for d, _, _ in data]
    points = [float(p or 0) for _, p, _ in data]
    voice = [float(v or 0) for _, _, v in data]

    fig = Figure(figsize=(10, 4))
    ax1 = fig.add_subplot(111)

    color_points = "#3498db"
    ax1.plot(dates, points, marker="o", color=color_points, linewidth=2.5, label=points_label)
    ax1.fill_between(dates, points, color=color_points, alpha=0.1)

    ax2 = ax1.twinx()
    color_voice = "#f1c40f"
    ax2.plot(dates, voice, marker="s", color=color_voice, linewidth=1.5, linestyle="--", label=voice_label)

    ax1.set_title(title, fontsize=14, pad=15)
    ax1.set_ylabel(y_points_label, color=color_points, fontsize=10)
    ax2.set_ylabel(y_voice_label, color=color_voice, fontsize=10)

    ax1.grid(True, alpha=0.3, linestyle=":")
    ax1.legend(loc="upper left")
    ax2.legend(loc="upper right")

    ax1.spines["top"].set_visible(False)
    ax2.spines["top"].set_visible(False)

    return _figure_to_bytes(fig, dpi=120, transparent=False, facecolor="white")


async def render_chart_async(func, *args, **kwargs) -> io.BytesIO | None:
    return await asyncio.to_thread(func, *args, **kwargs)
