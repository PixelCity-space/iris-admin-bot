"""E2E Wave 3 Scenarios 128-134: Boost Detection, Card Caching, Embed Formatting, and Role Panels."""

import copy
import datetime
from types import SimpleNamespace

import discord

from iris.config import Config, Messages
from iris.discord.cogs.boost import BoostCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from tests.e2e.harness import FakeInteraction, FakeMessage


async def test_scenario_128_boost_system_msg_uses_fetch_member_and_dedups_member_update(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "BOOST", {**Config.BOOST, "mode": "embed"})

    async def fake_fetch_member(uid):
        return alice if uid == alice.id else None

    monkeypatch.setattr(guild, "get_member", lambda uid: None)
    monkeypatch.setattr(guild, "fetch_member", fake_fetch_member)

    t = {"now": 100.0}
    monkeypatch.setattr("iris.discord.cogs.boost.time.monotonic", lambda: t["now"])

    cog = BoostCog(bot)
    author_stub = SimpleNamespace(id=alice.id, bot=False)
    sys_msg = SimpleNamespace(
        guild=guild,
        author=author_stub,
        type=discord.MessageType.premium_guild_subscription,
    )
    await cog.on_message(sys_msg)

    t["now"] = 101.0
    before = SimpleNamespace(id=alice.id, bot=False, premium_since=None)
    after = alice
    after.premium_since = datetime.datetime.now(datetime.timezone.utc)
    await cog.on_member_update(before, after)

    assert len(refs["boost"].messages) == 1
    assert alice.mention in refs["boost"].messages[0].content


async def test_scenario_129_two_members_boosting_within_2s_both_receive_notifications(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "BOOST", {**Config.BOOST, "mode": "embed"})

    t = {"now": 200.0}
    monkeypatch.setattr("iris.discord.cogs.boost.time.monotonic", lambda: t["now"])

    cog = BoostCog(bot)
    await cog.on_message(FakeMessage(12901, refs["general"], alice, msg_type=discord.MessageType.premium_guild_tier_2))
    t["now"] = 202.0
    await cog.on_message(FakeMessage(12902, refs["general"], bob, msg_type=discord.MessageType.premium_guild_tier_3))

    assert len(refs["boost"].messages) == 2
    assert alice.mention in refs["boost"].messages[0].content
    assert bob.mention in refs["boost"].messages[1].content


async def test_scenario_130_cached_local_bg_renders_distinct_png_cards_for_consecutive_joiners(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    monkeypatch.setattr(
        Config,
        "WELCOME",
        {
            **Config.WELCOME,
            "mode": "image",
            "images": ["assets/images/boost_bg.png"],
        },
    )

    alice = guild.add_member(111, "alice", display_name="AliceOne")
    bob = guild.add_member(222, "bob", display_name="BobTwo")

    cog = EventsCog(bot)
    await cog.on_member_join(alice)
    await cog.on_member_join(bob)

    assert len(refs["welcome"].messages) == 2
    m1, m2 = refs["welcome"].messages
    assert alice.mention in m1.content and bob.mention not in m1.content
    assert bob.mention in m2.content and alice.mention not in m2.content
    png1 = m1.files[0].fp.getvalue()
    png2 = m2.files[0].fp.getvalue()
    assert png1[:8] == b"\x89PNG\r\n\x1a\n" and png2[:8] == b"\x89PNG\r\n\x1a\n"
    assert png1 != png2


async def test_scenario_131_embed_welcome_excludes_bots_from_member_count_and_formats_fields(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    guild.add_member(881, "bot_a", bot=True)
    guild.add_member(882, "bot_b", bot=True)
    guild.add_member(111, "h1")
    guild.add_member(222, "h2")
    guild.add_member(333, "h3")
    h4 = guild.add_member(444, "h4")

    monkeypatch.setattr(
        Config,
        "WELCOME",
        {
            **Config.WELCOME,
            "mode": "embed",
            "title": "Welcome {user.display_name}",
            "description": "{user.mention} is human #{member_count}",
            "footer_text": "Humans: {member_count} | Boosts: {boost_count} (Tier {boost_tier})",
            "fields": [{"name": "Server", "value": "{guild.name} ({member_count})", "inline": True}],
        },
    )

    cog = EventsCog(bot)
    await cog.on_member_join(h4)

    embed = refs["welcome"].messages[0].embeds[0]
    assert "human #4" in embed.description
    assert "Humans: 4 | Boosts: 2 (Tier 1)" in embed.footer.text
    assert "(4)" in embed.fields[0].value


async def test_scenario_132_reaction_panel_resolves_role_and_custom_emoji_by_name(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_gamer = guild.add_role(5010, "Gamer", position=2)
    custom_emoji = SimpleNamespace(id=777111, name="wow_icon")
    guild.emojis.append(custom_emoji)
    alice = guild.add_member(111, "alice")

    # Provide __str__ matching Discord custom emoji format
    class _GuildEmoji:
        def __init__(self, eid, name):
            self.id = eid
            self.name = name

        def __str__(self):
            return f"<:{self.name}:{self.id}>"

    guild.emojis[:] = [_GuildEmoji(777111, "wow_icon")]

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "dynamic_names",
                "enabled": True,
                "channel_id": refs["general"].id,
                "mode": "buttons",
                "title": "Pick Roles",
                "mappings": [{"role_id": 0, "role_name": "Gamer", "emoji": "", "emoji_name": "wow_icon", "label": "Gamer"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.init_reaction_roles()

    inter = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{r_gamer.id}"}
    )
    await cog.on_interaction(inter)
    assert r_gamer in alice.roles


async def test_scenario_133_unchanged_panel_skips_edit_while_title_change_edits_in_place(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_sub = guild.add_role(5020, "Subscriber", position=2)
    panel_cfg = [
        {
            "identifier": "stable_panel",
            "enabled": True,
            "channel_id": refs["general"].id,
            "mode": "buttons",
            "title": "Original Title",
            "mappings": [{"role_id": r_sub.id, "label": "Sub", "emoji": "🔔"}],
        }
    ]
    monkeypatch.setattr(Config, "REACTION_ROLES", copy.deepcopy(panel_cfg))

    cog = ReactionRolesCog(bot)
    await cog.init_reaction_roles()
    assert len(refs["general"].messages) == 1
    msg = refs["general"].messages[0]
    assert len(msg.edited_history) == 0

    # 2nd reboot unchanged -> 0 edits.
    await cog.init_reaction_roles()
    assert len(refs["general"].messages) == 1
    assert len(msg.edited_history) == 0

    # 3rd reboot with modified title -> edits in place, no new message posted.
    panel_cfg[0]["title"] = "Updated Title"
    monkeypatch.setattr(Config, "REACTION_ROLES", copy.deepcopy(panel_cfg))
    await cog.init_reaction_roles()
    assert len(refs["general"].messages) == 1
    assert len(msg.edited_history) == 1


async def test_scenario_134_clicking_button_for_deleted_role_returns_localized_error(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    temp_role = guild.add_role(5030, "TempEventRole", position=2)
    alice = guild.add_member(111, "alice")

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "temp_panel",
                "enabled": True,
                "channel_id": refs["general"].id,
                "mode": "buttons",
                "title": "Events",
                "mappings": [{"role_id": temp_role.id, "label": "Event", "emoji": "🎉"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.init_reaction_roles()
    guild.roles.remove(temp_role)

    inter = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{temp_role.id}"}
    )
    await cog.on_interaction(inter)
    assert inter.replies[0]["content"] == Messages.RR_ERROR_ROLE_NOT_FOUND
    assert inter.replies[0]["ephemeral"] is True

