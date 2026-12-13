"""Shared pytest fixtures for Iris unit and integration tests."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from iris.bot import IrisBot


@pytest.fixture
def mock_bot():
    bot = IrisBot()
    bot.db = MagicMock()
    bot.db.close = AsyncMock()
    return bot

