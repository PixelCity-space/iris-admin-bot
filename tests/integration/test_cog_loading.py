"""Integration tests for loading all Discord cogs via IrisBot."""

import os

import pytest

from iris.bot import IrisBot


@pytest.mark.asyncio
async def test_bot_loads_all_cog_extensions_cleanly():
    bot = IrisBot()
    cogs_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "iris", "discord", "cogs")
    cog_files = sorted(f[:-3] for f in os.listdir(cogs_dir) if f.endswith(".py") and f != "__init__.py")

    for ext in cog_files:
        await bot.load_extension(f"iris.discord.cogs.{ext}")

    assert len(bot.cogs) == len(cog_files)
    await bot.close()

