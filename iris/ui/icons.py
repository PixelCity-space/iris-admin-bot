"""UI icon registry loaded from Config.EMOJIS with Unicode defaults."""

import discord

_DEFAULT_ICONS = {
    "CHART": "📊",
    "SUCCESS": "✅",
    "CONTROLLER": "🎮",
    "STATS": "📈",
    "COMMUNITY": "🤝",
    "ERROR": "❌",
    "WARNING": "⚠️",
    "SPOTIFY": "🎵",
    "GAMER": "🎮",
    "VARIETY": "🎯",
    "STREAMER": "📺",
    "TROPHY": "🏆",
    "VETERAN": "🎖️",
    "MEDAL_1": "🥇",
    "MEDAL_2": "🥈",
    "MEDAL_3": "🥉",
    "COOLDOWN": "⏳",
    "MEME": "🖼️",
    "ELITE_LOG": "🏆",
}


class Icons:
    CHART: discord.PartialEmoji | str = "📊"
    SUCCESS: discord.PartialEmoji | str = "✅"
    CONTROLLER: discord.PartialEmoji | str = "🎮"
    STATS: discord.PartialEmoji | str = "📈"
    COMMUNITY: discord.PartialEmoji | str = "🤝"
    ERROR: discord.PartialEmoji | str = "❌"
    WARNING: discord.PartialEmoji | str = "⚠️"
    SPOTIFY: discord.PartialEmoji | str = "🎵"
    GAMER: discord.PartialEmoji | str = "🎮"
    VARIETY: discord.PartialEmoji | str = "🎯"
    STREAMER: discord.PartialEmoji | str = "📺"
    TROPHY: discord.PartialEmoji | str = "🏆"
    VETERAN: discord.PartialEmoji | str = "🎖️"
    MEDAL_1: discord.PartialEmoji | str = "🥇"
    MEDAL_2: discord.PartialEmoji | str = "🥈"
    MEDAL_3: discord.PartialEmoji | str = "🥉"
    COOLDOWN: discord.PartialEmoji | str = "⏳"
    MEME: discord.PartialEmoji | str = "🖼️"
    ELITE_LOG: discord.PartialEmoji | str = "🏆"

    @classmethod
    def setup(cls, config=None) -> None:
        """Load custom emojis from config, falling back to Unicode defaults."""
        provided_data = getattr(config, "EMOJIS", {}) if config else {}
        all_keys = set(_DEFAULT_ICONS.keys()) | set(provided_data.keys())

        for key in all_keys:
            val = provided_data.get(key) or _DEFAULT_ICONS.get(key, "❓")
            if not isinstance(val, str):
                raise ValueError(f"Invalid emoji value for '{key}': expected str, got {type(val).__name__}")
            emoji = discord.PartialEmoji.from_str(val)
            if val.startswith("<") and emoji.id is None:
                raise ValueError(f"Malformed custom emoji string for '{key}': {val!r}")
            setattr(cls, key, emoji)

