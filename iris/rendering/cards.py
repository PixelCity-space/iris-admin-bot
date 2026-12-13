import asyncio
import hashlib
import io
import os
import random
import threading
import time
from collections import OrderedDict
from functools import lru_cache
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import aiohttp
from PIL import Image, ImageDraw, ImageFont

from iris.config import Config, log
from iris.utils import is_hex_color

_REMOTE_IMAGE_TTL_SECONDS = 300.0
_REMOTE_IMAGE_CACHE: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
_LOCAL_IMAGE_CACHE: OrderedDict[str, bytes] = OrderedDict()
_PREPARED_BG_CACHE: OrderedDict[tuple[str | bytes, int, int, str, int], Image.Image] = OrderedDict()
_OUTER_CARD_CACHE: OrderedDict[tuple[int, int, str], Image.Image] = OrderedDict()
_CARD_CACHE_LOCK = threading.Lock()


def _normalize_avatar_url(avatar_url: str, size: int = 256) -> str:
    """Request a compact avatar size from Discord CDN when no explicit size is specified."""
    try:
        parsed = urlparse(avatar_url)
        if parsed.netloc.lower() not in ("cdn.discordapp.com", "media.discordapp.net"):
            return avatar_url
        qs = parse_qs(parsed.query, keep_blank_values=True)
        if "size" in qs:
            return avatar_url
        qs["size"] = [str(size)]
        new_query = urlencode(qs, doseq=True)
        return urlunparse(parsed._replace(query=new_query))
    except Exception as e:
        log.debug(f"Could not normalize avatar URL '{avatar_url}': {type(e).__name__}: {e}")
        return avatar_url


async def fetch_image(
    url: str,
    session: aiohttp.ClientSession | None = None,
    use_cache: bool = True,
) -> bytes | None:
    """Download image bytes with timeout, reusing a shared session and optional TTL cache."""
    if use_cache:
        cached = _REMOTE_IMAGE_CACHE.get(url)
        if cached is not None:
            ts, cached_data = cached
            if (time.monotonic() - ts) < _REMOTE_IMAGE_TTL_SECONDS:
                _REMOTE_IMAGE_CACHE.move_to_end(url)
                return cached_data
            _REMOTE_IMAGE_CACHE.pop(url, None)

    timeout = aiohttp.ClientTimeout(total=15)

    async def _do_get(active_session: aiohttp.ClientSession) -> bytes | None:
        async with active_session.get(url, timeout=timeout) as resp:
            if resp.status == 200:
                return await resp.read()
            log.warning(f"Failed to fetch image from {url}: HTTP {resp.status}")
        return None

    try:
        if session is not None:
            data = await _do_get(session)
        else:
            async with aiohttp.ClientSession(timeout=timeout) as temp_session:
                data = await _do_get(temp_session)
        if data is not None and use_cache:
            _REMOTE_IMAGE_CACHE[url] = (time.monotonic(), data)
            _REMOTE_IMAGE_CACHE.move_to_end(url)
            while len(_REMOTE_IMAGE_CACHE) > 16:
                _REMOTE_IMAGE_CACHE.popitem(last=False)
        return data
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        log.error(f"Failed to fetch image from {url}: {type(e).__name__}: {e}", exc_info=True)
    return None


def _read_local_image(path_str: str) -> bytes | None:
    """Load an image file relative to workspace root or assets directory."""
    with _CARD_CACHE_LOCK:
        cached = _LOCAL_IMAGE_CACHE.get(path_str)
        if cached is not None:
            _LOCAL_IMAGE_CACHE.move_to_end(path_str)
            return cached
    candidates = [path_str] if os.path.isabs(path_str) else [
        os.path.join(Config.ROOT_DIR, path_str),
        os.path.join(Config.ASSETS_DIR, path_str),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            try:
                with open(candidate, "rb") as f:
                    data = f.read()
                with _CARD_CACHE_LOCK:
                    _LOCAL_IMAGE_CACHE[path_str] = data
                    _LOCAL_IMAGE_CACHE.move_to_end(path_str)
                    while len(_LOCAL_IMAGE_CACHE) > 16:
                        _LOCAL_IMAGE_CACHE.popitem(last=False)
                return data
            except OSError as e:
                log.error(f"Failed to read local image {candidate}: {e}")
                return None
    log.warning(f"Local background image not found: {path_str}")
    return None


def hex_to_rgba(
    hex_color: object,
    default: tuple[int, int, int, int] = (255, 255, 255, 255),
) -> tuple[int, int, int, int]:
    if not isinstance(hex_color, str):
        if hex_color is not None:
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
        return ImageFont.load_default()
    return ImageFont.truetype(font_path, size)


def _measure_text(draw: ImageDraw.ImageDraw, text: str, font, fallback_height: int) -> tuple[float, float]:
    try:
        bbox = draw.textbbox((0, 0), text, font=font)
        return bbox[2] - bbox[0], bbox[3] - bbox[1]
    except Exception as e:
        log.debug(f"textbbox measurement failed, falling back to textlength: {type(e).__name__}: {e}")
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
            log.warning(f"Failed to decode avatar image bytes, falling back to placeholder: {e}")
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


async def get_welcome_card(
    avatar_url: str | None,
    main_text: str,
    sub_text: str,
    bg_urls: list,
    style_config: dict,
    session: aiohttp.ClientSession | None = None,
) -> io.BytesIO:
    bg_bytes = None
    bg_cache_id: str | None = None
    solid_color_rgba = None
    bg_coro = None

    if bg_urls:
        bg_choice = str(random.choice(bg_urls)).strip()
        if is_hex_color(bg_choice):
            color_str = bg_choice if bg_choice.startswith("#") else f"#{bg_choice}"
            solid_color_rgba = hex_to_rgba(color_str, (40, 40, 40, 255))
        elif bg_choice.startswith(("http://", "https://")):
            bg_cache_id = bg_choice
            bg_coro = fetch_image(bg_choice, session=session, use_cache=True)
        else:
            bg_cache_id = bg_choice
            bg_coro = asyncio.to_thread(_read_local_image, bg_choice)

    avatar_coro = (
        fetch_image(_normalize_avatar_url(avatar_url), session=session)
        if avatar_url
        else None
    )
    if bg_coro is not None and avatar_coro is not None:
        bg_bytes, avatar_bytes = await asyncio.gather(bg_coro, avatar_coro)
    elif bg_coro is not None:
        bg_bytes = await bg_coro
        avatar_bytes = None
    elif avatar_coro is not None:
        avatar_bytes = await avatar_coro
    else:
        avatar_bytes = None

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
