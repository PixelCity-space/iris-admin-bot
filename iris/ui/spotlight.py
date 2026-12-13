"""Spotlight UI category metadata, metric formatting, and personal progress builders."""

from iris.config import Messages
from iris.ui.icons import Icons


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
    unit = specs[cat_id][2] if cat_id in specs else ""
    return f"{int(round(value))}{unit}"


def get_category_labels() -> dict[str, str]:
    """Return icon-prefixed localized category labels keyed by category ID."""
    return {cat_id: f"{icon} {label}" for cat_id, (icon, label, _unit) in get_category_specs().items()}


def build_personal_progress_lines(
    main_id: int,
    user_stats: dict,
    elite_data: dict,
) -> list[str]:
    """Build formatted personal progress comparison lines against current weekly leaders."""
    specs = [
        ("spotify", Icons.SPOTIFY, Messages.CAT_SPOTIFY, Messages.VIS_MIN_SUFFIX),
        ("gamer_total", Icons.GAMER, Messages.CAT_GAMER_TOTAL, Messages.VIS_MIN_SUFFIX),
        ("gamer_variety", Icons.VARIETY, Messages.CAT_GAMER_VARIETY, ""),
        ("streamer", Icons.STREAMER, Messages.CAT_STREAMER, Messages.VIS_MIN_SUFFIX),
        ("media", Icons.MEME, Messages.CAT_MEME, ""),
    ]
    lines: list[str] = []
    for cat_id, icon, label, unit in specs:
        my_val = int(user_stats.get(cat_id, 0) or 0)
        leader_entry = elite_data.get(cat_id)
        if leader_entry:
            leader_id, leader_raw, _ = leader_entry
            leader_val = int(leader_raw or 0)
            progress = f"`{my_val}{unit} / {leader_val}{unit}`"
            if leader_id == main_id and leader_val > 0:
                progress += f" — 👑 {Messages.WEEKLY_LEADING_TAG}"
        else:
            progress = f"`{my_val}{unit}`"
        lines.append(f"{icon} **{label}:** {progress}")
    return lines

