"""Color parsing and Discord attachment helpers."""

import io
from typing import Any

import discord

from iris.config.logging import log


def is_hex_color(value: str) -> bool:
    """Return True if value is a 6- or 8-digit RGB/RGBA hex string (with optional '#')."""
    stripped = value.lstrip("#")
    return len(stripped) in (6, 8) and all(c in "0123456789abcdefABCDEF" for c in stripped)


def parse_color(value: Any, default: int = 0x3498DB, *, strict: bool = True) -> int:
    """Parse RGB int or hex color strings like '#3498DB' or '0x3498DB' into an int."""
    if value is None:
        if strict:
            raise ValueError("Invalid hex color: expected str or int, got None")
        return default
    if isinstance(value, bool):
        if strict:
            raise ValueError(f"Invalid hex color: expected str or int, got bool ({value!r})")
        log.warning(f"Invalid hex color '{value}', falling back to {hex(default)}")
        return default
    if isinstance(value, int):
        if 0 <= value <= 0xFFFFFF:
            return value
        if strict:
            raise ValueError(f"Color integer out of 24-bit RGB range (0..0xFFFFFF): {value!r}")
        log.warning(f"Out-of-range color '{value}', falling back to {hex(default)}")
        return default
    if not isinstance(value, str):
        if strict:
            raise ValueError(f"Invalid hex color: expected str or int, got {type(value).__name__} ({value!r})")
        log.warning(f"Invalid hex color type '{type(value).__name__}', falling back to {hex(default)}")
        return default

    color_str = value.strip()
    if color_str.startswith("#"):
        color_str = "0x" + color_str[1:]
    try:
        parsed = int(color_str, 16)
    except (ValueError, TypeError) as err:
        if strict:
            raise ValueError(f"Invalid hex color '{value}'") from err
        log.warning(f"Invalid hex color '{value}', falling back to {hex(default)}")
        return default
    if not (0 <= parsed <= 0xFFFFFF):
        if strict:
            raise ValueError(f"Color value out of 24-bit RGB range (0..0xFFFFFF): {value!r}")
        log.warning(f"Out-of-range hex color '{value}', falling back to {hex(default)}")
        return default
    return parsed


def text_to_discord_file(content: str, filename: str) -> discord.File:
    """Create an in-memory discord.File from text content without touching disk."""
    buf = io.BytesIO(content.encode("utf-8"))
    buf.seek(0)
    return discord.File(fp=buf, filename=filename)

