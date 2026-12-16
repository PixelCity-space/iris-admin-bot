"""Pure Pillow welcome and boost notification card renderer."""

import asyncio
import hashlib
import io
import os
import threading
from collections import OrderedDict
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from iris.config import Config, log

_PREPARED_BG_CACHE: OrderedDict[tuple[str | bytes, int, int, str, int], Image.Image] = OrderedDict()
_OUTER_CARD_CACHE: OrderedDict[tuple[int, int, str], Image.Image] = OrderedDict()
_CARD_CACHE_LOCK = threading.Lock()


def hex_to_rgba(
    hex_color: object,
    default: tuple[int, int, int, int] = (255, 255, 255, 255),
) -> tuple[int, int, int, int]:
    if not isinstance(hex_color, str):
        log.warning(f"Invalid hex color '{hex_color}', falling back to {default}")
        return default
    stripped = hex_color.lstrip("#")
    try:
        if len(stripped) == 6:
            return (
                int(stripped[0:2], 16),
                int(stripped[2:4], 16),
                int(stripped[4:6], 16),
                255,
            )
        if len(stripped) == 8:
            return (
                int(stripped[0:2], 16),
                int(stripped[2:4], 16),
                int(stripped[4:6], 16),
                int(stripped[6:8], 16),
            )
        log.warning(f"Invalid hex color '{hex_color}', falling back to {default}")
    except ValueError:
        log.warning(f"Invalid hex color '{hex_color}', falling back to {default}")
    return default


@lru_cache(maxsize=16)
def _create_rounded_mask(w: int, h: int, radius: int) -> Image.Image:
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w, h), radius, fill=255)
    return mask


@lru_cache(maxsize=16)
def _create_circle_mask(size: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
    return mask


@lru_cache(maxsize=16)
def _create_avatar_ring_base(ring_size: int, ring_color_rgba: tuple[int, int, int, int]) -> Image.Image:
    ring = Image.new("RGBA", (ring_size, ring_size), (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse((0, 0, ring_size, ring_size), fill=ring_color_rgba)
    return ring


def _get_outer_card_layer(width: int, height: int, card_bg_color_hex: str) -> Image.Image:
    key = (width, height, card_bg_color_hex)
    with _CARD_CACHE_LOCK:
        cached = _OUTER_CARD_CACHE.get(key)
        if cached is not None:
            _OUTER_CARD_CACHE.move_to_end(key)
            return cached
    outer_card_color = hex_to_rgba(card_bg_color_hex, (25, 26, 28, 255))
    outer_card = Image.new("RGBA", (width, height), outer_card_color)
    outer_card.putalpha(_create_rounded_mask(width, height, 20))
    with _CARD_CACHE_LOCK:
        _OUTER_CARD_CACHE[key] = outer_card
        _OUTER_CARD_CACHE.move_to_end(key)
        while len(_OUTER_CARD_CACHE) > 16:
            _OUTER_CARD_CACHE.popitem(last=False)
    return outer_card


def _prepare_bg_layer(
    bg_bytes: bytes,
    inner_width: int,
    inner_height: int,
    overlay_color_hex: str,
    overlay_opacity: int,
    bg_cache_id: str | None = None,
) -> Image.Image | None:
    digest_or_id: str | bytes = bg_cache_id if bg_cache_id is not None else hashlib.blake2b(bg_bytes, digest_size=16).digest()
    cache_key = (digest_or_id, inner_width, inner_height, overlay_color_hex, overlay_opacity)
    with _CARD_CACHE_LOCK:
        cached = _PREPARED_BG_CACHE.get(cache_key)
        if cached is not None:
            _PREPARED_BG_CACHE.move_to_end(cache_key)
            return cached

    try:
        bg_image = Image.open(io.BytesIO(bg_bytes)).convert("RGBA")
        aspect_bg = bg_image.width / bg_image.height
        aspect_target = inner_width / inner_height
        if aspect_bg > aspect_target:
            new_width = int(aspect_bg * inner_height)
            bg_image = bg_image.resize((new_width, inner_height), Image.Resampling.LANCZOS)
            left = (new_width - inner_width) // 2
            inner_bg = bg_image.crop((left, 0, left + inner_width, inner_height))
        else:
            new_height = int(inner_width / aspect_bg)
            bg_image = bg_image.resize((inner_width, new_height), Image.Resampling.LANCZOS)
            top = (new_height - inner_height) // 2
            inner_bg = bg_image.crop((0, top, inner_width, top + inner_height))

        opacity = max(0, min(255, overlay_opacity))
        overlay_rgba = hex_to_rgba(overlay_color_hex, (0, 0, 0, 255))
        dark_overlay = Image.new("RGBA", inner_bg.size, (overlay_rgba[0], overlay_rgba[1], overlay_rgba[2], opacity))
        inner_bg = Image.alpha_composite(inner_bg, dark_overlay)
        inner_bg.putalpha(_create_rounded_mask(inner_width, inner_height, 15))
    except Exception as e:
        log.error(f"Error opening background image ({bg_cache_id or 'bytes'}): {type(e).__name__}: {e}", exc_info=True)
        return None

    with _CARD_CACHE_LOCK:
        _PREPARED_BG_CACHE[cache_key] = inner_bg
        _PREPARED_BG_CACHE.move_to_end(cache_key)
        while len(_PREPARED_BG_CACHE) > 16:
            _PREPARED_BG_CACHE.popitem(last=False)
    return inner_bg


@lru_cache(maxsize=4)
def _find_font_path(candidates: tuple[str, ...]) -> str | None:
    for fp in candidates:
        if os.path.exists(fp):
            return fp
    return None


_MAIN_FONT_CANDIDATES = (
    os.path.join(Config.FONTS_DIR, "Roboto-Bold.ttf"),
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
)

_SUB_FONT_CANDIDATES = (
    os.path.join(Config.FONTS_DIR, "Roboto-Regular.ttf"),
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-R.ttf",
)


@lru_cache(maxsize=64)
def _load_font(font_path: str | None, size: int):
    if font_path is None:
        log.warning(f"No bundled or system TTF font found; falling back to Pillow bitmap default font (size={size}).")
        return ImageFont.load_default()
    return ImageFont.truetype(font_path, size)


def _measure_text(draw: ImageDraw.ImageDraw, text: str, font, fallback_height: int) -> tuple[float, float]:
    try:
        bbox = draw.textbbox((0, 0), text, font=font)
        return bbox[2] - bbox[0], bbox[3] - bbox[1]
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as e:
        log.warning(
            f"textbbox measurement failed for len={len(text)} font={font!r}, "
            f"falling back to textlength: {type(e).__name__}: {e}",
            exc_info=True,
        )
        return draw.textlength(text, font=font), fallback_height


def _fit_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_path: str | None,
    start_size: int,
    min_size: int,
    max_width: int,
) -> tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont, float, float]:
    size = max(start_size, min_size)
    font = _load_font(font_path, size)
    tw, th = _measure_text(draw, text, font, size)

    while size > min_size and tw > max_width:
        size = max(min_size, size - 2)
        font = _load_font(font_path, size)
        tw, th = _measure_text(draw, text, font, size)

    if tw > max_width and text:
        lo, hi = 0, len(text)
        best_text = "..."
        best_w, best_h = _measure_text(draw, best_text, font, size)
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = f"{text[:mid]}..."
            cw, ch = _measure_text(draw, candidate, font, size)
            if cw <= max_width:
                best_text = candidate
                best_w, best_h = cw, ch
                lo = mid + 1
            else:
                hi = mid - 1
        text, tw, th = best_text, best_w, best_h

    return text, font, tw, th


def _render_welcome_card_sync(
    avatar_bytes: bytes | None,
    bg_bytes: bytes | None,
    solid_color_rgba: tuple[int, int, int, int] | None,
    main_text: str,
    sub_text: str,
    style_config: dict,
    bg_cache_id: str | None = None,
) -> io.BytesIO:
    width = style_config.get("card_width", 800)
    height = style_config.get("card_height", 300)
    avatar_size = style_config.get("avatar_size", 150)
    font_size_main = style_config.get("font_size_main", 36)
    font_size_sub = style_config.get("font_size_sub", 26)

    main_color_hex = style_config.get("card_main_color", "#ffffff")
    sub_color_hex = style_config.get("card_sub_color", "#c8c8c8")
    overlay_color_hex = style_config.get("overlay_color", "#000000")
    overlay_opacity = style_config.get("overlay_opacity", 90)
    card_bg_color_hex = style_config.get("card_bg_color", "#191A1C")
    avatar_ring_color_hex = style_config.get("avatar_ring_color", "#ffffff")
    padding_x = style_config.get("card_padding_x", 15)
    padding_y = style_config.get("card_padding_y", 15)
    inner_width = width - (padding_x * 2)
    inner_height = height - (padding_y * 2)
    if width <= 0 or height <= 0 or inner_width <= 0 or inner_height <= 0 or avatar_size <= 0:
        raise ValueError(
            f"Invalid welcome card dimensions: width={width}, height={height}, "
            f"padding=({padding_x}, {padding_y}), avatar_size={avatar_size}"
        )

    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))

    outer_card = _get_outer_card_layer(width, height, card_bg_color_hex)
    canvas.paste(outer_card, (0, 0), outer_card)

    inner_bg = None
    if solid_color_rgba is not None:
        inner_bg = Image.new("RGBA", (inner_width, inner_height), solid_color_rgba)
        inner_bg.putalpha(_create_rounded_mask(inner_width, inner_height, 15))
    elif bg_bytes:
        inner_bg = _prepare_bg_layer(
            bg_bytes, inner_width, inner_height, overlay_color_hex, overlay_opacity, bg_cache_id=bg_cache_id
        )

    if inner_bg:
        canvas.paste(inner_bg, (padding_x, padding_y), inner_bg)

    if avatar_bytes:
        try:
            avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA")
        except Exception as e:
            log.warning(
                f"Failed to decode avatar image bytes ({len(avatar_bytes)}B), falling back to placeholder: "
                f"{type(e).__name__}: {e}",
                exc_info=True,
            )
            avatar = Image.new("RGBA", (150, 150), (100, 100, 100, 255))
    else:
        avatar = Image.new("RGBA", (150, 150), (100, 100, 100, 255))

    avatar = avatar.resize((avatar_size, avatar_size), Image.Resampling.LANCZOS)
    avatar.putalpha(_create_circle_mask(avatar_size))

    ring_size = avatar_size + 8
    ring_color_rgba = hex_to_rgba(avatar_ring_color_hex, (255, 255, 255, 255))
    ring = _create_avatar_ring_base(ring_size, ring_color_rgba).copy()
    ring.paste(avatar, (4, 4), avatar)

    main_font_path = _find_font_path(_MAIN_FONT_CANDIDATES)
    sub_font_path = _find_font_path(_SUB_FONT_CANDIDATES)

    max_allowed_width = max(100, inner_width - 40)
    measure_draw = ImageDraw.Draw(canvas)

    main_text, font_main, tw, th = _fit_text(
        measure_draw, main_text, main_font_path, font_size_main, 22, max_allowed_width
    )
    sub_text, font_sub, stw, sth = _fit_text(
        measure_draw, sub_text, sub_font_path, font_size_sub, 16, max_allowed_width
    )

    space1 = style_config.get("text_margin_top", 10)
    space2 = style_config.get("text_spacing", 10)
    total_height = ring_size + space1 + th + space2 + sth

    avatar_x = (width - ring_size) // 2
    avatar_y = (height - total_height) // 2
    canvas.paste(ring, (avatar_x, avatar_y), ring)

    main_color_rgba = hex_to_rgba(main_color_hex, (255, 255, 255, 255))
    sub_color_rgba = hex_to_rgba(sub_color_hex, (200, 200, 200, 255))

    main_y = avatar_y + ring_size + space1
    measure_draw.text(((width - tw) // 2, main_y), main_text, fill=main_color_rgba, font=font_main)

    sub_y = main_y + th + space2
    measure_draw.text(((width - stw) // 2, sub_y), sub_text, fill=sub_color_rgba, font=font_sub)

    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG", compress_level=1)
    buffer.seek(0)
    return buffer


async def render_welcome_card_async(
    avatar_bytes: bytes | None,
    bg_bytes: bytes | None,
    solid_color_rgba: tuple[int, int, int, int] | None,
    main_text: str,
    sub_text: str,
    style_config: dict,
    bg_cache_id: str | None = None,
) -> io.BytesIO:
    """Render a welcome/boost card PNG off the event loop from preloaded image bytes."""
    return await asyncio.to_thread(
        _render_welcome_card_sync,
        avatar_bytes,
        bg_bytes,
        solid_color_rgba,
        main_text,
        sub_text,
        style_config,
        bg_cache_id,
    )
