"""UI icon registry loaded from Config.EMOJIS with Unicode defaults."""

import discord

_DEFAULT_ICONS = {
    "CHART": "📊", "ROCKET": "🚀", "SUCCESS": "✅", "TRASH": "🗑️",
    "CONTROLLER": "🎮", "STATS": "📈", "COMMUNITY": "🤝", "ERROR": "❌",
    "WARNING": "⚠️", "SPOTIFY": "🎵", "GAMER": "🎮",
    "VARIETY": "🎯", "STREAMER": "📺", "TROPHY": "🏆", "VETERAN": "🎖️",
    "MEDAL_1": "🥇", "MEDAL_2": "🥈", "MEDAL_3": "🥉", "TOOLS": "🛠️",
    "LIGHTNING": "⚡", "COOLDOWN": "⏳", "MEME": "🖼️",
    "ROLE_ADMIN": "👑", "ROLE_TESTER": "🧪", "ROLE_USER": "👤",
    "CHAN_ADMIN": "🛠️", "CHAN_STATS": "📊", "CHAN_ANY": "🌐",
    "LOCK": "🔒", "ELITE_LOG": "🏆", "PREV_PAGE": "⬅️", "NEXT_PAGE": "➡️",
}


class Icons:
    CHART: discord.PartialEmoji | str = "📊"
    ROCKET: discord.PartialEmoji | str = "🚀"
    SUCCESS: discord.PartialEmoji | str = "✅"
    TRASH: discord.PartialEmoji | str = "🗑️"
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
    TOOLS: discord.PartialEmoji | str = "🛠️"
    LIGHTNING: discord.PartialEmoji | str = "⚡"
    COOLDOWN: discord.PartialEmoji | str = "⏳"
    MEME: discord.PartialEmoji | str = "🖼️"
    ROLE_ADMIN: discord.PartialEmoji | str = "👑"
    ROLE_TESTER: discord.PartialEmoji | str = "🧪"
    ROLE_USER: discord.PartialEmoji | str = "👤"
    CHAN_ADMIN: discord.PartialEmoji | str = "🛠️"
    CHAN_STATS: discord.PartialEmoji | str = "📊"
    CHAN_ANY: discord.PartialEmoji | str = "🌐"
    LOCK: discord.PartialEmoji | str = "🔒"
    ELITE_LOG: discord.PartialEmoji | str = "🏆"
    PREV_PAGE: discord.PartialEmoji | str = "⬅️"
    NEXT_PAGE: discord.PartialEmoji | str = "➡️"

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

