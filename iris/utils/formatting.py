"""Color parsing, description formatting, and Discord attachment helpers."""

import io
from typing import Any

import discord


def parse_color(value: Any, default: int = 0x3498DB) -> int:
    """Parse hex color strings like '#3498DB' or '0x3498DB' into an int."""
    if value is None:
        return default
    color_str = str(value).strip()
    if color_str.startswith("#"):
        color_str = "0x" + color_str[1:]
    try:
        return int(color_str, 16)
    except (ValueError, TypeError):
        return default


def format_desc(text: str, guild: discord.Guild | None = None, bot_name: str = "Iris") -> str:
    """Replace config placeholders like {admin_id} or {prefix} in UI descriptions."""
    if not text:
        return text

    from iris.config import Config

    admin_val = str(Config.ADMIN_CHANNEL_ID)
    stats_val = str(Config.STATS_CHANNEL_ID)

    if guild:
        admin_obj = guild.get_channel(Config.ADMIN_CHANNEL_ID)
        if admin_obj:
            admin_val = admin_obj.name

        stats_obj = guild.get_channel(Config.STATS_CHANNEL_ID)
        if stats_obj:
            stats_val = stats_obj.name

    try:
        return text.format(
            admin_id=admin_val,
            stats_id=stats_val,
            prefix=Config.PREFIX,
            suffix=Config.SUFFIX,
            bot_name=bot_name,
        )
    except (KeyError, ValueError, IndexError):
        return text


def text_to_discord_file(content: str, filename: str) -> discord.File:
    """Create an in-memory discord.File from text content without touching disk."""
    buf = io.BytesIO(content.encode("utf-8"))
    buf.seek(0)
    return discord.File(fp=buf, filename=filename)

