"""Wave 10 Adversarial E2E Scenarios (19 - 38): Elites, Stats, Analytics & Notifications."""

import datetime
import io
import json
import shutil
import warnings
from types import SimpleNamespace

import discord
import pytest
from PIL import Image

from iris.config import Config, Messages
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.boost import BoostCog
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.stats import StatsCog
from iris.services import card_assets
from iris.services.elites import ElitesService
from iris.ui.icons import Icons
from iris.ui.views import ModernLeaderboardView
from tests.e2e.fakes import FakeInteraction, FakeMessage, move_member_voice


def _patch_clock(monkeypatch, now_dt: datetime.datetime) -> None:
    today = now_dt.date()
    for mod in (
        "iris.utils",
        "iris.db.repositories.activity",
        "iris.db.repositories.analytics",
        "iris.db.repositories.archive",
        "iris.db.repositories.elites",
        "iris.db.repositories.games",
        "iris.db.repositories.stats",
        "iris.db.repositories.voice",
        "iris.services.activity",
        "iris.services.voice_tracker",
        "iris.services.elites",
        "iris.services.analytics",
        "iris.discord.cogs.elites",
        "iris.discord.cogs.analytics",
        "iris.ui.spotlight",
    ):
        monkeypatch.setattr(f"{mod}.utc_now", lambda _d=now_dt: _d, raising=False)
        monkeypatch.setattr(f"{mod}.utc_today", lambda _t=today: _t, raising=False)


def _walk_components(items):
    out = []
    for item in items:
        out.append(item)
        children = getattr(item, "children", None)
        if children:
            out.extend(_walk_components(children))
    return out


def _view_texts(view) -> str:
    parts = []
    for item in _walk_components(view.children):
        if isinstance(item, discord.ui.TextDisplay):
            parts.append(item.content)
    return "\n".join(parts)


def _make_png_bytes(color=(40, 110, 190, 255), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeEmoji:
    def __init__(self, emoji_id: int, name: str, animated: bool = False):
        self.id = emoji_id
        self.name = name
        self.animated = animated

    def __str__(self) -> str:
        prefix = "a" if self.animated else ""
        return f"<{prefix}:{self.name}:{self.id}>"


# ---------------------------------------------------------------------------
# Feature 5: Weekly Elites rollover and /elites Spotlight UI (19 - 26)
# ---------------------------------------------------------------------------


async def test_w10_19_disabled_elite_category_omitted_from_elites_standings_and_progress(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_spoti = guild.add_role(3101, "SpotiViber", position=2)
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": r_spoti.id, "name": "SpotiViber", "enabled": True},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    now = datetime.datetime(2026, 4, 22, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, date, spotify_minutes, stream_minutes) "
            "VALUES ($1, $2, $3, 45.0, 90.0)",
            alice.id,
            guild.id,
            now.date(),
        )

    cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alice, refs["general"])
    await cog.elites.callback(cog, inter)

    rendered = _view_texts(inter.replies[0]["view"])
    assert f"<@&{r_spoti.id}>" in rendered
    assert "StreamMaster" not in rendered and "Showrunner" not in rendered and "GodGamer" not in rendered, (
        f"Disabled Elite categories leaked into /elites card:\n{rendered}"
    )


async def test_w10_20_empty_elite_week_strips_outgoing_roles_without_monday_rerun_loop(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_spoti = guild.add_role(3101, "SpotiViber", position=2)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_spoti])
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": r_spoti.id, "name": "SpotiViber", "enabled": True},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    mon_w1 = datetime.date(2026, 4, 13)
    await db.elites.log_elite_wins_batch([(alice.id, guild.id, "spotify", mon_w1)])

    mon_w2_early = datetime.datetime(2026, 4, 20, 0, 5, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, mon_w2_early)
    service = ElitesService(db)
    await service.run_weekly_elites(guild, now=mon_w2_early)
    assert r_spoti not in alice.roles

    stats_calls = 0
    orig_get_stats = db.elites.get_weekly_elite_stats

    async def spy_stats(*args, **kwargs):
        nonlocal stats_calls
        stats_calls += 1
        return await orig_get_stats(*args, **kwargs)

    monkeypatch.setattr(db.elites, "get_weekly_elite_stats", spy_stats)

    mon_w2_later = datetime.datetime(2026, 4, 20, 0, 35, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, mon_w2_later)
    await service.run_weekly_elites(guild, now=mon_w2_later)

    assert stats_calls == 0, (
        "Empty Monday week left last_run stale and re-executed weekly elites on subsequent Monday ticks"
    )


async def test_w10_21_elites_spotlight_and_icon_ranking_consistent_right_after_rollover(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_spoti = guild.add_role(3101, "SpotiViber", position=2)
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": r_spoti.id, "name": "SpotiViber", "enabled": True},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    await db.elites.log_elite_wins_batch([
        (alice.id, guild.id, "spotify", datetime.date(2026, 4, 6)),
        (alice.id, guild.id, "spotify", datetime.date(2026, 4, 13)),
    ])
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, date, spotify_minutes) VALUES ($1, $2, $3, 120.0)",
            alice.id,
            guild.id,
            datetime.date(2026, 4, 19),
        )

    cog = ElitesCog(bot)
    before_rollover = datetime.datetime(2026, 4, 20, 0, 1, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, before_rollover)
    inter_before = FakeInteraction(guild, alice, refs["general"])
    await cog.elites.callback(cog, inter_before)
    assert "2/5" in _view_texts(inter_before.replies[0]["view"])

    rollover_dt = datetime.datetime(2026, 4, 20, 0, 5, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, rollover_dt)
    await cog.service.run_weekly_elites(guild, now=rollover_dt)

    after_dt = datetime.datetime(2026, 4, 20, 0, 5, 10, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, after_dt)
    inter_after = FakeInteraction(guild, alice, refs["general"])
    await cog.elites.callback(cog, inter_after)
    spotlight_txt = _view_texts(inter_after.replies[0]["view"])

    inter_tab = FakeInteraction(
        guild, alice, refs["general"],
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "elites:leaderboard"},
    )
    await cog.on_interaction(inter_tab)
    hof_txt = _view_texts(inter_tab.edits[0]["view"])

    assert "3/5" in hof_txt
    assert "3/5" in spotlight_txt, (
        f"Weekly Spotlight showed stale cached wins after Monday rollover while Icon Ranking updated:\n{spotlight_txt}"
    )


async def test_w10_22_fractional_spotlight_minutes_agree_across_badge_progress_and_ties(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    charlie = guild.add_member(333, "charlie")
    r_spoti = guild.add_role(3101, "SpotiViber", position=2)
    r_god = guild.add_role(3102, "GodGamer", position=2)
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": r_spoti.id, "name": "SpotiViber", "enabled": True},
        "godgamer": {"role_id": r_god.id, "name": "GodGamer", "enabled": True},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    now = datetime.datetime(2026, 4, 22, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, date, spotify_minutes) VALUES ($1, $2, $3, 59.8)",
            alice.id, guild.id, now.date(),
        )
        await conn.execute(
            "INSERT INTO daily_game_stats (user_id, guild_id, date, game_name, minutes) VALUES ($1, $2, $3, 'WoW', 120.4)",
            bob.id, guild.id, now.date(),
        )
        await conn.execute(
            "INSERT INTO daily_game_stats (user_id, guild_id, date, game_name, minutes) VALUES ($1, $2, $3, 'WoW', 119.6)",
            charlie.id, guild.id, now.date(),
        )

    cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alice, refs["general"])
    await cog.elites.callback(cog, inter)
    rendered = _view_texts(inter.replies[0]["view"])

    # Leader line rounds 59.8 -> 60m, while progress truncates int(59.8) -> 59m
    assert "59m / 59m" not in rendered, (
        f"Fractional rounding/truncation mismatch on same /elites card (60m leader vs 59m progress):\n{rendered}"
    )
    # Bob (120.4) legitimately beats Charlie (119.6), must not show tied tag
    assert "tied" not in rendered.lower(), (
        f"Fractional rounding falsely labeled runner-up as tied when Bob (120.4m) led Charlie (119.6m):\n{rendered}"
    )


async def test_w10_23_alt_running_elites_when_main_departed_or_excluded(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(101, "main_bob", roles=[guild.default_role, refs["r_s1"]])
    alt_bob = guild.add_member(202, "alt_bob")
    charlie = guild.add_member(333, "charlie")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    r_god = guild.add_role(3102, "GodGamer", position=2)
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": 0, "name": "SpotiViber", "enabled": False},
        "godgamer": {"role_id": r_god.id, "name": "GodGamer", "enabled": True},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    now = datetime.datetime(2026, 4, 22, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, date, game_minutes) VALUES "
            "($1, $2, $3, 180.0), ($4, $2, $3, 60.0)",
            main_bob.id, guild.id, now.date(), charlie.id,
        )

    cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alt_bob, refs["general"])
    await cog.elites.callback(cog, inter)
    rendered = _view_texts(inter.replies[0]["view"])

    assert charlie.display_name in rendered and main_bob.display_name not in rendered
    assert "Leading" not in rendered and "Vezeted" not in rendered, (
        f"Excluded Main's Alt saw 'Leading!' on personal progress despite Main being excluded:\n{rendered}"
    )


async def test_w10_24_prior_winner_excluded_before_monday_loses_role_and_promotes_second(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_spoti = guild.add_role(3101, "SpotiViber", position=2)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_spoti])
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": r_spoti.id, "name": "SpotiViber", "enabled": True},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    await db.elites.log_elite_wins_batch([(alice.id, guild.id, "spotify", datetime.date(2026, 4, 13))])
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, date, spotify_minutes) VALUES "
            "($1, $2, $3, 200.0), ($4, $2, $3, 100.0)",
            alice.id, guild.id, datetime.date(2026, 4, 19), bob.id,
        )

    # Alice receives exclude role (Stage 1) before Monday rollover
    alice.roles.append(refs["r_s1"])
    mon = datetime.datetime(2026, 4, 20, 0, 5, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, mon)
    await ElitesService(db).run_weekly_elites(guild, now=mon)

    assert r_spoti not in alice.roles
    assert r_spoti in bob.roles


async def test_w10_25_partial_503_on_multi_winner_monday_rollover_recovers_on_retry(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    r_spoti = guild.add_role(3101, "SpotiViber", position=2)
    r_streamer = guild.add_role(3102, "StreamMaster", position=2)
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": r_spoti.id, "name": "SpotiViber", "enabled": True},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": r_streamer.id, "name": "StreamMaster", "enabled": True},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, date, spotify_minutes, stream_minutes) VALUES "
            "($1, $2, $3, 100.0, 0.0), ($4, $2, $3, 0.0, 100.0)",
            alice.id, guild.id, datetime.date(2026, 4, 19), bob.id,
        )

    orig_bob_add = bob.add_roles

    async def transient_503(*roles):
        resp = SimpleNamespace(status=503, reason="Service Unavailable")
        raise discord.HTTPException(resp, "503")

    monkeypatch.setattr(bob, "add_roles", transient_503)
    mon = datetime.datetime(2026, 4, 20, 0, 5, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, mon)
    service = ElitesService(db)
    with pytest.raises(discord.HTTPException):
        await service.run_weekly_elites(guild, now=mon)

    assert r_spoti in alice.roles
    assert r_streamer not in bob.roles

    monkeypatch.setattr(bob, "add_roles", orig_bob_add)
    await service.run_weekly_elites(guild, now=mon + datetime.timedelta(minutes=30))

    assert r_streamer in bob.roles
    assert (await db.elites.get_elite_wins(alice.id, guild.id)).get("spotify") == 1
    assert (await db.elites.get_elite_wins(bob.id, guild.id)).get("streamer") == 1


async def test_w10_26_buffered_media_appears_immediately_in_elites_progress(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_media = guild.add_role(3105, "MemeLord", position=2)
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": 0, "name": "SpotiViber", "enabled": False},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": r_media.id, "name": "MemeLord", "enabled": True},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    bot.activity_tracker.buffer.enabled = True
    events_cog = EventsCog(bot)
    for i in range(5):
        await events_cog.on_message(
            FakeMessage(
                3100 + i,
                refs["general"],
                alice,
                content="",
                attachments=[SimpleNamespace(url=f"https://cdn.example.com/meme_{i}.png")],
            )
        )

    Messages.load_language("en")
    try:
        elites_cog = ElitesCog(bot)
        inter = FakeInteraction(guild, alice, refs["general"])
        await elites_cog.elites.callback(elites_cog, inter)
        rendered = _view_texts(inter.replies[0]["view"])

        assert "5 items" in rendered, (
            f"Buffered media posts missing from /elites progress and standings:\n{rendered}"
        )
    finally:
        Messages.load_language("en")


# ---------------------------------------------------------------------------
# Feature 6: Leaderboards (/top) and personal profiles (/me) (27 - 30)
# ---------------------------------------------------------------------------


async def test_w10_27_rank_38_surges_into_warm_top10_cache_via_live_voice_and_buffer(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    t0 = datetime.datetime(2026, 4, 20, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)

    members = [guild.add_member(1000 + i, f"user_{i}") for i in range(1, 41)]
    async with db.pool.acquire() as conn:
        for idx, m in enumerate(members, start=1):
            pts = float(250 - idx * 5) if idx != 38 else 5.0
            await conn.execute(
                "INSERT INTO user_activity (user_id, guild_id, message_count, points_total, last_active) VALUES ($1, $2, 10, $3, $4)",
                m.id, guild.id, pts, t0,
            )

    stats_cog = StatsCog(bot)
    inter_warm = FakeInteraction(guild, members[0], refs["general"])
    await stats_cog.top.callback(stats_cog, inter_warm, timeframe="alltime")
    assert members[37].mention not in _view_texts(inter_warm.replies[0]["view"])

    # Rank #38 joins live voice streaming with #39 + sends buffered chat while cache is warm
    events_cog = EventsCog(bot)
    b, a = move_member_voice(members[38], refs["voice1"])
    await events_cog.on_voice_state_update(members[38], b, a)
    b, a = move_member_voice(members[37], refs["voice1"], self_stream=True)
    await events_cog.on_voice_state_update(members[37], b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=60))
    bot.activity_tracker.buffer.enabled = True
    await events_cog.on_message(FakeMessage(4001, refs["general"], members[37], content="A" * 200))

    inter_hot = FakeInteraction(guild, members[0], refs["general"])
    await stats_cog.top.callback(stats_cog, inter_hot, timeframe="alltime")
    rendered = _view_texts(inter_hot.replies[0]["view"])

    assert members[37].mention in rendered, (
        f"Rank #38 surging via live voice + buffered chat did not break into warm /top Top 10:\n{rendered}"
    )


async def test_w10_28_leaderboard_limit_above_16_rejected_before_discord_component_limit(e2e_env, tmp_path, monkeypatch):
    bot, guild, db, refs = e2e_env
    shutil.copytree(Config.CONFIG_DIR, tmp_path, dirs_exist_ok=True)
    bot_path = tmp_path / "bot.json"
    bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
    bot_data["channels"]["guild_id"] = guild.id
    bot_data["roles"]["stage_1_id"] = refs["r_s1"].id
    bot_data["roles"]["stage_2_id"] = refs["r_s2"].id
    bot_data["roles"]["basic_member_role_id"] = refs["r_basic"].id
    bot_data["ui"]["leaderboard_limit"] = 20
    bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")

    snapshot = Config._snapshot_domain_attrs()
    orig_dir = Config.CONFIG_DIR
    orig_token = Config.TOKEN
    orig_db = Config.DATABASE_URL
    try:
        Config.CONFIG_DIR = str(tmp_path)
        Config.TOKEN = "test-token"
        Config.DATABASE_URL = "postgresql://localhost/test"
        Config.initialize()
        err = Config.validate()
    finally:
        Config.CONFIG_DIR = orig_dir
        Config.TOKEN = orig_token
        Config.DATABASE_URL = orig_db
        for k, v in snapshot.items():
            setattr(Config, k, v)

    # Discord Components V2 enforces max 40 total components; 20 entries exceeds 40 and raises ValueError
    with pytest.raises(ValueError, match="maximum number of children exceeded"):
        ModernLeaderboardView(
            [
                SimpleNamespace(user_id=i, points=100 - i, messages=10, reactions=0, voice_minutes=0, media_count=0, stream_minutes=0)
                for i in range(1, 21)
            ],
            "alltime",
            guild,
        )
    assert err is not None, (
        "Config.validate() allowed leaderboard_limit=20 even though ModernLeaderboardView exceeds Discord's 40-component limit"
    )


async def test_w10_29_custom_static_and_animated_emojis_render_across_top_me_and_elites(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_spoti = guild.add_role(3101, "SpotiViber", position=2)
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": r_spoti.id, "name": "SpotiViber", "enabled": True},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    static_em = _FakeEmoji(123456789012345678, "iris_star", animated=False)
    anim_em = _FakeEmoji(123456789012345679, "iris_fire", animated=True)
    monkeypatch.setattr(Config, "EMOJIS", {
        "MEDAL_1": str(static_em),
        "SPOTIFY": str(anim_em),
        "TROPHY": str(static_em),
    })

    try:
        Icons.setup(Config)
        Messages.load_language("en")

        now = datetime.datetime(2026, 4, 22, 12, 0, tzinfo=datetime.UTC)
        _patch_clock(monkeypatch, now)
        async with db.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO user_activity (user_id, guild_id, message_count, points_total, spotify_minutes, last_active) "
                "VALUES ($1, $2, 10, 100.0, 40.0, $3)",
                alice.id, guild.id, now,
            )
            await conn.execute(
                "INSERT INTO daily_stats (user_id, guild_id, date, points, messages, spotify_minutes) "
                "VALUES ($1, $2, $3, 100.0, 10, 40.0)",
                alice.id, guild.id, now.date(),
            )

        stats_cog = StatsCog(bot)
        elites_cog = ElitesCog(bot)

        i_top = FakeInteraction(guild, alice, refs["general"])
        await stats_cog.top.callback(stats_cog, i_top, timeframe="alltime")
        i_me = FakeInteraction(guild, alice, refs["general"])
        await stats_cog.me.callback(stats_cog, i_me)
        i_elites = FakeInteraction(guild, alice, refs["general"])
        await elites_cog.elites.callback(elites_cog, i_elites)

        top_txt = _view_texts(i_top.replies[0]["view"])
        me_txt = _view_texts(i_me.replies[0]["view"])
        elites_txt = _view_texts(i_elites.replies[0]["view"])
        assert str(static_em) in top_txt
        assert str(static_em) in elites_txt
        assert len(me_txt) > 0
    finally:
        monkeypatch.undo()
        Icons.setup(Config)
        Messages.load_language("en")


async def test_w10_30_chartless_me_profile_switches_weekly_and_monthly_cleanly(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    now = datetime.datetime(2026, 4, 22, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)

    old_date = (now - datetime.timedelta(days=15)).date()
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, message_count, points_total, last_active) VALUES ($1, $2, 20, 150.0, $3)",
            bob.id, guild.id, now - datetime.timedelta(days=15),
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, date, messages, points) VALUES ($1, $2, $3, 20, 150.0)",
            bob.id, guild.id, old_date,
        )

    stats_cog = StatsCog(bot)
    inter = FakeInteraction(guild, bob, refs["general"])
    await stats_cog.me.callback(stats_cog, inter)
    assert inter.replies[0]["file"] is None

    inter_top = FakeInteraction(guild, bob, refs["general"])
    await stats_cog.top.callback(stats_cog, inter_top, timeframe="alltime")

    inter_w = FakeInteraction(
        guild, bob, refs["general"],
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "top:alltime:weekly"},
    )
    await stats_cog.on_interaction(inter_w)
    assert inter_w.edits[0]["attachments"] == []

    inter_show = FakeInteraction(
        guild, bob, refs["general"],
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "top:weekly:show_me"},
    )
    await stats_cog.on_interaction(inter_show)
    assert inter_show.replies[0]["file"] is None
    assert "150" in _view_texts(inter_show.replies[0]["view"])


# ---------------------------------------------------------------------------
# Feature 7: Server analysis charts and Matplotlib rendering (31 - 34)
# ---------------------------------------------------------------------------


async def test_w10_31_mathtext_dollar_and_backslash_names_render_safely_in_charts(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    troll_nick = guild.add_member(111, "vip_user", display_name=r"$\_vip_/$")
    dollar_voice = guild.add_channel(2010, r"$cash\room$", channel_type=discord.ChannelType.voice)
    dollar_text = guild.add_channel(1010, r"$memes\chat$", channel_type=discord.ChannelType.text)

    now = datetime.datetime(2026, 4, 22, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, message_count, points_total, voice_minutes, last_active) "
            "VALUES ($1, $2, 10, 100.0, 30.0, $3)",
            troll_nick.id, guild.id, now,
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, messages, points, voice_minutes) VALUES ($1, $2, $3, $4, 10, 100.0, 30.0)",
            troll_nick.id, guild.id, dollar_text.id, now.date(),
        )
        await conn.execute(
            "INSERT INTO voice_sessions (user_id, guild_id, channel_id, start_time, end_time, duration_minutes) "
            "VALUES ($1, $2, $3, $4, $5, 30.0)",
            troll_nick.id, guild.id, dollar_voice.id, now - datetime.timedelta(minutes=30), now,
        )

    stats_cog = StatsCog(bot)
    i_me = FakeInteraction(guild, troll_nick, refs["general"])
    await stats_cog.me.callback(stats_cog, i_me)
    assert i_me.replies[0]["file"] is not None, "/me chart crashed on '$'/'\\' display name"

    analytics_cog = AnalyticsCog(bot)
    for chart_type in ("dedication", "voice", "text_channels"):
        inter = FakeInteraction(guild, troll_nick, refs["general"])
        await analytics_cog.server_analysis.callback(analytics_cog, inter, type=chart_type, timeframe="7")
        assert inter.replies and inter.replies[0].get("file") is not None, (
            f"/server-analysis type={chart_type} failed to render PNG due to '$'/'\\' mathtext name"
        )


async def test_w10_32_low_activity_30s_voice_and_two_messages_render_without_collapsed_axes(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime(2026, 4, 22, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO voice_sessions (user_id, guild_id, channel_id, start_time, end_time, duration_minutes) "
            "VALUES ($1, $2, $3, $4, $5, 0.5)",
            alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(seconds=30), now,
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, messages, points) "
            "VALUES ($1, $2, $3, $4, 2, 4.0)",
            alice.id, guild.id, refs["general"].id, now.date(),
        )

    analytics_cog = AnalyticsCog(bot)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for chart_type in ("voice", "text_channels"):
            inter = FakeInteraction(guild, alice, refs["general"])
            await analytics_cog.server_analysis.callback(analytics_cog, inter, type=chart_type, timeframe="7")
            f = inter.replies[0]["file"]
            assert f is not None
            img = Image.open(f.fp)
            assert img.size[0] > 0 and img.size[1] > 0

    layout_warns = [w for w in caught if "constrained_layout" in str(w.message) or "collapsed" in str(w.message)]
    assert not layout_warns, f"Low-magnitude bar charts collapsed constrained_layout: {[str(w.message) for w in layout_warns]}"


async def test_w10_33_language_hot_reload_invalidates_cached_server_analysis_pngs(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime(2026, 4, 22, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO voice_sessions (user_id, guild_id, channel_id, start_time, end_time, duration_minutes) "
            "VALUES ($1, $2, $3, $4, $5, 30.0)",
            alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=30), now,
        )

    analytics_cog = AnalyticsCog(bot)
    try:
        monkeypatch.setattr(Config, "LANGUAGE", "hu")
        Messages.load_language("hu")
        inter_hu = FakeInteraction(guild, alice, refs["general"])
        await analytics_cog.server_analysis.callback(analytics_cog, inter_hu, type="voice", timeframe="30")
        png_hu = inter_hu.replies[0]["file"].fp.getvalue()

        monkeypatch.setattr(Config, "LANGUAGE", "en")
        Messages.load_language("en")
        inter_en = FakeInteraction(guild, alice, refs["general"])
        await analytics_cog.server_analysis.callback(analytics_cog, inter_en, type="voice", timeframe="30")
        png_en = inter_en.replies[0]["file"].fp.getvalue()

        assert png_hu != png_en, (
            "/server-analysis served stale Hungarian cached PNG within 120s after language hot-reload to English"
        )
    finally:
        Messages.load_language("en")


async def test_w10_34_archive_prune_invalidates_cached_peak_heatmap(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime(2026, 4, 22, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO messages (message_id, channel_id, guild_id, user_id, username, content, timestamp) VALUES "
            "(5201, $1, $2, $3, 'alice', 'old', $4), (5202, $1, $2, $3, 'alice', 'recent', $5)",
            refs["general"].id, guild.id, alice.id,
            now - datetime.timedelta(days=45),
            now - datetime.timedelta(hours=1),
        )

    analytics_cog = AnalyticsCog(bot)
    inter1 = FakeInteraction(guild, alice, refs["general"])
    await analytics_cog.server_analysis.callback(analytics_cog, inter1, type="peak", timeframe="alltime")
    png1 = inter1.replies[0]["file"].fp.getvalue()

    deleted = await db.archive.prune_database(30)
    assert deleted == 1

    inter2 = FakeInteraction(guild, alice, refs["general"])
    await analytics_cog.server_analysis.callback(analytics_cog, inter2, type="peak", timeframe="alltime")
    png2 = inter2.replies[0]["file"].fp.getvalue()
    assert png1 != png2


# ---------------------------------------------------------------------------
# Feature 8: Welcome, leave, and Nitro boost notifications (35 - 38)
# ---------------------------------------------------------------------------


async def test_w10_35_repeat_nitro_boost_and_immediate_departure_fetch_member_not_found(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    alice.premium_since = datetime.datetime(2026, 3, 1, tzinfo=datetime.UTC)
    png_bytes = _make_png_bytes()

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    cog = BoostCog(bot)

    # Second boost: premium_since did not change from None -> only system message fires
    msg_alice = FakeMessage(
        6001, refs["general"], alice, content="", msg_type=discord.MessageType.premium_guild_subscription
    )
    await cog.on_message(msg_alice)
    assert len(refs["boost"].messages) == 1

    # Booster immediately left before lookup: author is a bare discord.User-like object
    departed_user = SimpleNamespace(id=987654, bot=False, name="charlie")
    msg_charlie = FakeMessage(
        6002, refs["general"], departed_user, content="", msg_type=discord.MessageType.premium_guild_subscription
    )
    await cog.on_message(msg_charlie)
    assert len(refs["boost"].messages) == 1


async def test_w10_36_default_image_mode_leave_renders_png_with_post_departure_count(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    for i in range(1, 51):
        guild.add_member(1000 + i, f"human_{i}")
    guild.add_member(8001, "bot_helper", bot=True)
    # guild already has guild.me (bot=True), so 50 humans + 2 bots
    leaver = guild.get_member(1050)
    assert leaver is not None

    monkeypatch.setattr(Config, "LEAVE", {
        "enabled": True,
        "mode": "image",
        "channel_id": refs["welcome"].id,
        "greeting": "Bye {user.name}, now {member_count} members",
        "card_main_text": "{user.name} left",
        "card_sub_text": "{member_count} remaining",
        "images": ["0c0d10"],
        "card_width": 1100,
        "card_height": 500,
    })
    png_bytes = _make_png_bytes()

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    guild.members.remove(leaver)
    await EventsCog(bot).on_member_remove(leaver)

    assert len(refs["welcome"].messages) == 1
    msg = refs["welcome"].messages[0]
    assert msg.files and msg.files[0].filename == "notification.png"
    assert "49" in msg.content


async def test_w10_37_portrait_background_and_http_200_html_page_render_valid_welcome_png(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    avatar_png = _make_png_bytes(size=(64, 64))
    portrait_bg = _make_png_bytes(color=(120, 40, 90, 255), size=(400, 1200))

    async def fake_fetch(url, session=None, use_cache=True):
        if "portrait" in url:
            return portrait_bg
        if "html200" in url:
            return b"<html><body>Login required</body></html>"
        return avatar_png

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    cog = EventsCog(bot)

    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "images": ["https://cdn.example.com/portrait.png"]})
    await cog.on_member_join(alice)
    img1 = Image.open(refs["welcome"].messages[0].files[0].fp)
    assert img1.size == (1100, 500)

    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "images": ["https://cdn.example.com/html200.png"]})
    await cog.on_member_join(bob)
    img2 = Image.open(refs["welcome"].messages[1].files[0].fp)
    assert img2.size == (1100, 500)


async def test_w10_38_single_string_images_and_embed_missing_attach_files_degrade_cleanly(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    avatar_png = _make_png_bytes(size=(64, 64))

    async def fake_fetch(url, session=None, use_cache=True):
        return avatar_png

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    cog = EventsCog(bot)

    # Single string path in image mode should load the actual background (not random.choice single char)
    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "images": "assets/images/boost_bg.png"})
    await cog.on_member_join(alice)
    bytes_with_str_bg = refs["welcome"].messages[0].files[0].fp.getvalue()

    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "images": ["assets/images/boost_bg.png"]})
    await cog.on_member_join(alice)
    bytes_with_list_bg = refs["welcome"].messages[1].files[0].fp.getvalue()

    assert bytes_with_str_bg == bytes_with_list_bg, (
        "Image mode with single-string 'images' path picked a single character instead of loading boost_bg.png"
    )

    # Embed mode with valid local file when channel lacks attach_files permission -> fallback text greeting
    refs["welcome"].bot_permissions = discord.Permissions(send_messages=True, embed_links=True, attach_files=False)
    monkeypatch.setattr(Config, "WELCOME", {
        "enabled": True,
        "mode": "embed",
        "channel_id": refs["welcome"].id,
        "greeting": "Fallback {user.mention}",
        "title": "Hi",
        "description": "Welcome {user.name}",
        "images": ["assets/images/boost_bg.png"],
    })
    await cog.on_member_join(bob)
    assert len(refs["welcome"].messages) == 3
    assert "Fallback <@222>" in refs["welcome"].messages[2].content
