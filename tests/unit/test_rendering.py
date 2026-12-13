"""Unit tests for iris.rendering.cards and iris.rendering.charts."""

import datetime
import io

import pytest

from iris.rendering.cards import _render_welcome_card_sync, hex_to_rgba
from iris.rendering.charts import draw_peak_heatmap, draw_user_activity_chart, draw_voice_usage_bars, render_chart_async


@pytest.mark.asyncio
async def test_visualizers_and_image_card_render_in_memory():
    heatmap = await render_chart_async(
        draw_peak_heatmap,
        [[1, 14, 12], [2, 18, 25]],
        "Peak",
        "Hour",
        "Day",
        ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
    )
    assert isinstance(heatmap, io.BytesIO)
    assert heatmap.getvalue().startswith(b"\x89PNG")

    bars = await render_chart_async(
        draw_voice_usage_bars, [("General", 45.0), ("Gaming", 120.0)], "Voice", "Mins", "Channel"
    )
    assert isinstance(bars, io.BytesIO)
    assert bars.getvalue().startswith(b"\x89PNG")

    line = await render_chart_async(
        draw_user_activity_chart,
        [(datetime.date(2026, 5, 1), 50.0, 20.0), (datetime.date(2026, 5, 2), 80.0, 35.0)],
        "User",
    )
    assert isinstance(line, io.BytesIO)
    assert line.getvalue().startswith(b"\x89PNG")

    assert hex_to_rgba("#112233") == (0x11, 0x22, 0x33, 255)
    card = _render_welcome_card_sync(
        None, None, (20, 25, 30, 255), "Test User", "Member #1", {"card_width": 600, "card_height": 250}
    )
    assert card.getvalue().startswith(b"\x89PNG")

