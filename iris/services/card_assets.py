"""Remote and local image asset loading, caching, and welcome-card orchestration."""

import asyncio
import os
import random
import threading
import time
from collections import OrderedDict
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import aiohttp

from iris.config import Config, log
from iris.rendering.cards import hex_to_rgba, render_welcome_card_async
from iris.utils import is_hex_color

_REMOTE_IMAGE_TTL_SECONDS = 300.0
_REMOTE_IMAGE_CACHE: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
_LOCAL_IMAGE_CACHE: OrderedDict[str, bytes] = OrderedDict()
_ASSET_CACHE_LOCK = threading.Lock()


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
    except (ValueError, TypeError, AttributeError) as e:
        log.warning(f"Could not normalize avatar URL '{avatar_url}': {type(e).__name__}: {e}")
        return avatar_url


async def fetch_image(
    url: str,
    session: aiohttp.ClientSession | None = None,
    use_cache: bool = True,
) -> bytes | None:
    """Download image bytes with timeout, reusing a shared session and optional TTL cache."""
    if use_cache:
        with _ASSET_CACHE_LOCK:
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
            with _ASSET_CACHE_LOCK:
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
    with _ASSET_CACHE_LOCK:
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
                with _ASSET_CACHE_LOCK:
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


async def get_welcome_card(
    avatar_url: str | None,
    main_text: str,
    sub_text: str,
    bg_urls: list,
    style_config: dict,
    session: aiohttp.ClientSession | None = None,
):
    """Fetch remote/local card assets and render a welcome/boost card PNG buffer."""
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

    return await render_welcome_card_async(
        avatar_bytes,
        bg_bytes,
        solid_color_rgba,
        main_text,
        sub_text,
        style_config,
        bg_cache_id=bg_cache_id,
    )

