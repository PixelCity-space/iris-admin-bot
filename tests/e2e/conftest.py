"""Shared pytest fixtures for Iris E2E tests."""

import pytest

from tests.e2e.fakes import FakeBot, FakeGuild
from tests.e2e.harness import apply_default_test_config
from tests.e2e.memory_db import create_in_memory_db


@pytest.fixture
async def e2e_env(monkeypatch):
    """Provide a fresh in-memory PostgreSQL DB, stateful guild, bot, and domain refs."""
    guild = FakeGuild(guild_id=100, name="Iris E2E Guild", owner_id=1)
    refs = apply_default_test_config(monkeypatch, guild)
    db = await create_in_memory_db()
    bot = FakeBot(db, guild, bot_owner_ids={1})
    try:
        yield bot, guild, db, refs
    finally:
        await db.close()

