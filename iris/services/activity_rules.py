"""Pure message scoring and media detection rules."""

import re

import discord

from iris.config import Config


class ActivityProcessor:
    """Calculates message activity points and detects media content."""

    _compiled_patterns_src: tuple[str, ...] = ()
    _compiled_patterns: list[re.Pattern] = []
    _repeat_char_re: re.Pattern = re.compile(r"(.)\1{2,}")
    _edge_punct_re: re.Pattern = re.compile(r"^[\W_]+|[\W_]+$")
    _url_re: re.Pattern = re.compile(r"https?://\S+", re.IGNORECASE)

    @classmethod
    def _get_media_patterns(cls) -> list[re.Pattern]:
        current = tuple(Config.MEDIA_PATTERNS)
        if current != cls._compiled_patterns_src:
            cls._compiled_patterns = [re.compile(p, re.IGNORECASE) for p in current]
            cls._compiled_patterns_src = current
        return cls._compiled_patterns

    @classmethod
    def _effective_message_text(cls, content: str, normalized_content: str | None = None) -> str:
        normalized = normalized_content if normalized_content is not None else " ".join((content or "").split())
        if not normalized:
            return ""
        text_only = cls._url_re.sub("", normalized).strip()
        if not text_only:
            return ""
        collapsed_chars = cls._repeat_char_re.sub(r"\1\1\1", text_only)
        unique_words: dict[str, None] = {}
        for word in collapsed_chars.split():
            token = cls._edge_punct_re.sub("", word.lower())
            if token:
                unique_words[token] = None
        return " ".join(unique_words)

    @classmethod
    def calculate_message_points(cls, content: str, normalized_content: str | None = None) -> float:
        score = Config.POINTS_MESSAGE_BASE
        effective = cls._effective_message_text(content, normalized_content=normalized_content)
        length_bonus = len(effective) / Config.POINTS_MESSAGE_SCALE
        score += min(length_bonus, Config.POINTS_MESSAGE_MAX)
        return score

    @classmethod
    def contains_media(cls, content: str) -> bool:
        if not content:
            return False
        lower = content.lower()
        if "http://" not in lower and "https://" not in lower:
            return False
        return any(pattern.search(content) for pattern in cls._get_media_patterns())

    @classmethod
    def extract_message_content(cls, message: discord.Message) -> str:
        """Return message text, falling back to forwarded message_snapshots when content is empty."""
        if message is None:
            raise ValueError("extract_message_content requires a non-None discord.Message")
        content = message.content or ""
        if content.strip():
            return content
        snapshots = getattr(message, "message_snapshots", None) or ()
        snap_parts = [
            (getattr(snap, "content", "") or "").strip()
            for snap in snapshots
            if getattr(snap, "content", None)
        ]
        return "\n".join(p for p in snap_parts if p)

    @classmethod
    def is_media(cls, message: discord.Message) -> bool:
        if message is None:
            raise ValueError("is_media requires a non-None discord.Message")
        if message.attachments:
            return True
        if cls.contains_media(message.content or ""):
            return True
        for snap in getattr(message, "message_snapshots", None) or ():
            if getattr(snap, "attachments", None):
                return True
            if cls.contains_media(getattr(snap, "content", "") or ""):
                return True
        return False

