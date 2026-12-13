"""E2E Scenarios 01-05: Message & Media Activity Tracking and Inactivity Transitions."""

import datetime

from iris.config import Config
from iris.discord.cogs.events import EventsCog
from iris.services.activity import ActivityProcessor
from tests.e2e.harness import FakeMessage


async def test_scenario_01_text_plus_media_awards_combined_points_atomically(e2e_env):
    bot, guild, db, refs = e2e_env
    cog = EventsCog(bot)
    alice = guild.add_member(111, "alice")

    content = "Check out this cool video on YouTube right now! https://youtu.be/abc123"
    msg = FakeMessage(1, refs["general"], alice, content=content)
    await cog.on_message(msg)

    row = await db.activity.get_user_data(alice.id, guild.id)
    expected = ActivityProcessor.calculate_message_points(content) + Config.POINTS_MEDIA_BONUS
    assert row is not None
    assert row["message_count"] == 1
    assert row["media_count"] == 1
    assert abs(row["points_total"] - expected) < 1e-4

    async with db.pool.acquire() as conn:
        ds = await conn.fetchrow(
            "SELECT messages, media_count, points FROM daily_stats WHERE user_id = $1 AND guild_id = $2",
            alice.id,
            guild.id,
        )
    assert ds["messages"] == 1
    assert ds["media_count"] == 1
    assert abs(ds["points"] - expected) < 1e-4


async def test_scenario_02_alt_account_activity_rolls_up_to_main(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob")
    alt_bob = guild.add_member(200, "alt_bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(2, refs["general"], alt_bob, content="hello from alt"))

    main_row = await db.activity.get_user_data(main_bob.id, guild.id)
    alt_row = await db.activity.get_user_data(alt_bob.id, guild.id)
    assert main_row is not None and main_row["message_count"] == 1
    assert alt_row is None


async def test_scenario_03_bot_and_excluded_channels_ignored(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    other_bot = guild.add_member(888, "other_bot", bot=True)

    old_ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=15)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, points_total) VALUES ($1, $2, $3, 10)",
            alice.id,
            guild.id,
            old_ts.replace(tzinfo=None),
        )

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(3, refs["excluded"], alice, content="spamming in excluded"))
    await cog.on_message(FakeMessage(4, refs["general"], other_bot, content="bot speaking"))

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row["points_total"] == 10
    assert (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - row["last_active"]).days >= 14
    assert await db.activity.get_user_data(other_bot.id, guild.id) is None


async def test_scenario_04_stage_1_member_returning_transitions_to_stage_2(e2e_env):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(112, "charlie", roles=[guild.default_role, refs["r_s1"]])

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(5, refs["general"], charlie, content="I am back"))

    assert refs["r_s1"] not in charlie.roles
    assert refs["r_s2"] in charlie.roles
    row = await db.activity.get_user_data(charlie.id, guild.id)
    assert row["returned_at"] is not None

    # Second message inside 60s window must NOT strip Stage 2 prematurely.
    await cog.on_message(FakeMessage(6, refs["general"], charlie, content="second msg immediately"))
    assert refs["r_s2"] in charlie.roles


async def test_scenario_05_stage_2_member_clears_after_cooldown_window(e2e_env):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(112, "charlie", roles=[guild.default_role, refs["r_s2"]])
    two_mins_ago = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=2)

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, returned_at) VALUES ($1, $2, $3, $4)",
            charlie.id,
            guild.id,
            two_mins_ago.replace(tzinfo=None),
            two_mins_ago.replace(tzinfo=None),
        )

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(7, refs["general"], charlie, content="active after cooldown"))

    assert refs["r_s2"] not in charlie.roles
    row = await db.activity.get_user_data(charlie.id, guild.id)
    assert row["returned_at"] is None

