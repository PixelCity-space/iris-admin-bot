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
        """Load custom emojis from config, falling back to Unicode defaults only for omitted keys."""
        provided_data = config.EMOJIS if config is not None else {}
        if not isinstance(provided_data, dict):
            raise TypeError(f"Config.EMOJIS must be a dict, got {type(provided_data).__name__}")
        all_keys = set(_DEFAULT_ICONS.keys()) | set(provided_data.keys())

        for key in all_keys:
            if key in provided_data:
                val = provided_data[key]
                if not isinstance(val, str) or not val.strip():
                    raise ValueError(f"Invalid emoji value for '{key}': expected non-empty str, got {val!r}")
            else:
                val = _DEFAULT_ICONS.get(key)
                if val is None:
                    raise ValueError(f"Missing default icon for '{key}'")
            emoji = discord.PartialEmoji.from_str(val)
            if val.startswith("<") and emoji.id is None:
                raise ValueError(f"Malformed custom emoji string for '{key}': {val!r}")
            setattr(cls, key, emoji)

