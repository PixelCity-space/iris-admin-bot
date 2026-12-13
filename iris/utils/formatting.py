"""Color parsing, description formatting, and Discord attachment helpers."""

import io
from typing import Any

import discord

from iris.config.logging import log


def is_hex_color(value: str) -> bool:
    """Return True if value is a 6- or 8-digit RGB/RGBA hex string (with optional '#')."""
    stripped = value.lstrip("#")
    return len(stripped) in (6, 8) and all(c in "0123456789abcdefABCDEF" for c in stripped)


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
        log.warning(f"Invalid hex color '{value}', falling back to {hex(default)}")
        return default


def format_desc(
    text: str,
    guild: discord.Guild | None = None,
    bot_name: str = "Iris",
    *,
    admin_channel_id: int = 0,
    prefix: str = "!",
    suffix: str = "",
) -> str:
    """Replace config placeholders like {admin_id} or {prefix} in UI descriptions."""
    if not text:
        return text

    admin_val = str(admin_channel_id)

    if guild:
        admin_obj = guild.get_channel(admin_channel_id)
        if admin_obj:
            admin_val = admin_obj.name

    try:
        return text.format(
            admin_id=admin_val,
            prefix=prefix,
            suffix=suffix,
            bot_name=bot_name,
        )
    except (KeyError, ValueError, IndexError) as e:
        log.warning(f"Failed to format description template: {e}")
        return text


def text_to_discord_file(content: str, filename: str) -> discord.File:
    """Create an in-memory discord.File from text content without touching disk."""
    buf = io.BytesIO(content.encode("utf-8"))
    buf.seek(0)
    return discord.File(fp=buf, filename=filename)

