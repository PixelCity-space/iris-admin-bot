"""In-memory Discord guild, member, channel, message, interaction, and bot doubles."""

import asyncio
import datetime
from types import SimpleNamespace
from typing import Any

import discord
from discord.ext import commands

from iris.db import DBManager
from iris.services.activity import ActivityTracker
from iris.services.archive import ArchiveService
from iris.services.game_tracker import GameTracker
from iris.services.inactivity import InactivityService
from iris.services.metadata_sync import MetadataSyncService
from iris.services.stats import StatsEngine
from iris.services.voice_tracker import VoiceTracker


def _forbidden(reason: str = "Missing Permissions") -> discord.Forbidden:
    resp: Any = SimpleNamespace(status=403, reason=reason)
    return discord.Forbidden(resp, reason)


def _not_found(reason: str = "Unknown Message") -> discord.NotFound:
    resp: Any = SimpleNamespace(status=404, reason=reason)
    return discord.NotFound(resp, reason)


class FakeAsset:
    def __init__(self, url: str = "https://cdn.example.com/avatar.png"):
        self.url = url


class FakeRole:
    def __init__(
        self,
        role_id: int,
        name: str,
        guild: "FakeGuild",
        position: int = 1,
        color: int = 0xFFFFFF,
        permissions: discord.Permissions | None = None,
        is_default: bool = False,
    ):
        self.id = role_id
        self.name = name
        self.guild = guild
        self.position = position
        self.color = discord.Color(color)
        self.permissions = permissions or discord.Permissions.none()
        self.hoist = False
        self.mentionable = False
        self.managed = False
        self._is_default = is_default

    def is_default(self) -> bool:
        return self._is_default

    @property
    def mention(self) -> str:
        return "@everyone" if self._is_default else f"<@&{self.id}>"

    @property
    def members(self) -> list["FakeMember"]:
        if self._is_default:
            return list(self.guild.members)
        return [m for m in self.guild.members if self in m.roles]

    async def edit(self, *, name: str | None = None, color: discord.Color | None = None, reason: str | None = None):
        bot_member = self.guild.me
        if not bot_member or not bot_member.guild_permissions.manage_roles:
            raise _forbidden("Missing manage_roles")
        if self.position >= bot_member.top_role.position:
            raise _forbidden("Role hierarchy too high")
        if name is not None:
            self.name = name
        if color is not None:
            self.color = color

    async def delete(self, *, reason: str | None = None):
        bot_member = self.guild.me
        if not bot_member or not bot_member.guild_permissions.manage_roles:
            raise _forbidden("Missing manage_roles")
        if self.position >= bot_member.top_role.position:
            raise _forbidden("Role hierarchy too high")
        if self in self.guild.roles:
            self.guild.roles.remove(self)


class FakeVoiceState:
    def __init__(
        self,
        channel: "FakeChannel | None" = None,
        self_mute: bool = False,
        mute: bool = False,
        self_deaf: bool = False,
        deaf: bool = False,
        self_stream: bool = False,
        self_video: bool = False,
        suppress: bool = False,
    ):
        self.channel = channel
        self.self_mute = self_mute
        self.mute = mute
        self.self_deaf = self_deaf
        self.deaf = deaf
        self.self_stream = self_stream
        self.self_video = self_video
        self.suppress = suppress


class FakeMember:
    def __init__(
        self,
        user_id: int,
        name: str,
        guild: "FakeGuild",
        display_name: str | None = None,
        bot: bool = False,
        joined_at: datetime.datetime | None = None,
        created_at: datetime.datetime | None = None,
        roles: list[FakeRole] | None = None,
    ):
        self.id = user_id
        self.name = name
        self.display_name = display_name or name
        self.nick = None
        self.guild = guild
        self.bot = bot
        self.joined_at = joined_at or datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC)
        self.created_at = created_at or datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
        self.roles: list[FakeRole] = list(roles) if roles is not None else [guild.default_role]
        self.activities: list[Any] = []
        self.voice: FakeVoiceState | None = None
        self.premium_since: datetime.datetime | None = None
        self.display_avatar = FakeAsset(f"https://cdn.example.com/avatar/{user_id}.png")

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"

    @property
    def top_role(self) -> FakeRole:
        return max(self.roles, key=lambda r: r.position)

    @property
    def guild_permissions(self) -> discord.Permissions:
        perms = discord.Permissions.none()
        for r in self.roles:
            perms.value |= r.permissions.value
        if self.guild.owner_id == self.id or perms.administrator:
            return discord.Permissions.all()
        return perms

    def __str__(self) -> str:
        return self.name

    def _assert_can_manage(self, roles: tuple[FakeRole, ...]) -> None:
        bot_member = self.guild.me
        if not bot_member or not bot_member.guild_permissions.manage_roles:
            raise _forbidden("Missing manage_roles")
        bot_top = bot_member.top_role.position
        for r in roles:
            if r.position >= bot_top:
                raise _forbidden(f"Role '{r.name}' hierarchy >= bot top role")

    async def add_roles(self, *roles: FakeRole) -> None:
        self._assert_can_manage(roles)
        for r in roles:
            if r not in self.roles:
                self.roles.append(r)

    async def remove_roles(self, *roles: FakeRole) -> None:
        self._assert_can_manage(roles)
        for r in roles:
            if r in self.roles:
                self.roles.remove(r)


class FakeReaction:
    def __init__(self, emoji: str):
        self.emoji = emoji
        self.removed_users: list[int] = []

    async def remove(self, user: FakeMember) -> None:
        self.removed_users.append(user.id)


class FakeMessage:
    def __init__(
        self,
        message_id: int,
        channel: Any,
        author: Any,
        content: str = "",
        attachments: list[Any] | None = None,
        embeds: list[discord.Embed] | None = None,
        view: Any = None,
        files: list[discord.File] | None = None,
        created_at: datetime.datetime | None = None,
        msg_type: discord.MessageType = discord.MessageType.default,
        allowed_mentions: discord.AllowedMentions | None = None,
        stickers: list[Any] | None = None,
        poll: Any = None,
        webhook_id: int | None = None,
        message_snapshots: list[Any] | None = None,
    ):
        self.id = message_id
        self.channel = channel
        self.guild = channel.guild
        self.author = author
        self.content = content
        self.attachments = attachments or []
        self.embeds = embeds or []
        self.view = view
        self.components: list[Any] = (
            view.to_components() if view is not None and hasattr(view, "to_components") else []
        )
        self.files = files or []
        self.created_at = created_at or datetime.datetime.now(datetime.UTC)
        self.type = msg_type
        self.allowed_mentions = allowed_mentions
        self.stickers: list[Any] = stickers or []
        self.poll: Any = poll
        self.webhook_id: int | None = webhook_id
        self.message_snapshots: list[Any] = message_snapshots or []
        self.reactions_added: list[str] = []
        self.reactions: list[FakeReaction] = []
        self.edited_history: list[dict[str, Any]] = []

    async def edit(self, *, content: str | None = None, embed=None, view=None, attachments=None):
        if content is not None:
            self.content = content
        if embed is not None:
            self.embeds = [embed]
        if view is not None:
            self.view = view
            if hasattr(view, "to_components"):
                self.components = view.to_components()
        self.edited_history.append({"content": content, "embed": embed, "view": view})

    async def delete(self) -> None:
        if self in self.channel.messages:
            self.channel.messages.remove(self)

    async def add_reaction(self, emoji: str) -> None:
        self.reactions_added.append(emoji)
        self.reactions.append(FakeReaction(emoji))

    async def clear_reactions(self) -> None:
        self.reactions.clear()
        self.reactions_added.clear()


class FakeChannel:
    def __init__(
        self,
        channel_id: int,
        name: str,
        guild: "FakeGuild",
        channel_type: discord.ChannelType = discord.ChannelType.text,
        category: "FakeChannel | None" = None,
        position: int = 0,
        bot_permissions: discord.Permissions | None = None,
    ):
        self.id = channel_id
        self.name = name
        self.type = channel_type
        self.guild = guild
        self.category = category
        self.position = position
        self.overwrites: dict[Any, discord.PermissionOverwrite] = {}
        self.bot_permissions = bot_permissions or discord.Permissions.all()
        self.messages: list[FakeMessage] = []
        self.voice_members: list[FakeMember] = []
        self._next_msg_id = channel_id * 1000 + 1

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    @property
    def members(self) -> list[FakeMember]:
        return list(self.voice_members)

    def permissions_for(self, target: Any) -> discord.Permissions:
        if self.guild.me and target == self.guild.me:
            return self.bot_permissions
        ow = self.overwrites.get(target)
        if ow and ow.view_channel is not None:
            return discord.Permissions(view_channel=ow.view_channel)
        return discord.Permissions(view_channel=True)

    def overwrites_for(self, target: Any) -> discord.PermissionOverwrite:
        return self.overwrites.get(target, discord.PermissionOverwrite())

    async def send(
        self,
        content: str | None = None,
        *,
        embed=None,
        file=None,
        view=None,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> FakeMessage:
        if not self.bot_permissions.send_messages:
            raise _forbidden("Missing send_messages")
        if file is not None and not self.bot_permissions.attach_files:
            raise _forbidden("Missing attach_files")

        msg = FakeMessage(
            message_id=self._next_msg_id,
            channel=self,
            author=self.guild.me or FakeMember(9999, "Iris", self.guild, bot=True),
            content=content or "",
            embeds=[embed] if embed else [],
            view=view,
            files=[file] if file else [],
            allowed_mentions=allowed_mentions,
        )
        self._next_msg_id += 1
        self.messages.append(msg)
        return msg

    async def fetch_message(self, message_id: int) -> FakeMessage:
        if not self.bot_permissions.read_message_history:
            raise _forbidden("Missing read_message_history")
        for m in self.messages:
            if m.id == message_id:
                return m
        raise _not_found()

    async def history(self, limit: int = 100, before: discord.Object | None = None):
        if not self.bot_permissions.read_message_history:
            raise _forbidden("Missing read_message_history")
        ordered = sorted(self.messages, key=lambda m: m.id, reverse=True)
        if before is not None:
            ordered = [m for m in ordered if m.id < before.id]
        for m in ordered[:limit]:
            yield m


class FakeGuild:
    def __init__(self, guild_id: int = 100, name: str = "Iris Test Guild", owner_id: int = 1):
        self.id = guild_id
        self.name = name
        self.owner_id = owner_id
        self.icon = FakeAsset("https://cdn.example.com/guild.png")
        self.premium_subscription_count = 2
        self.premium_tier = 1
        self.roles: list[FakeRole] = []
        self.channels: list[FakeChannel] = []
        self.members: list[FakeMember] = []
        self.emojis: list[Any] = []
        self.audit_entries: list[Any] = []
        self.afk_channel: FakeChannel | None = None
        self.me: FakeMember | None = None

        self.default_role = FakeRole(guild_id, "@everyone", self, position=0, is_default=True)
        self.roles.append(self.default_role)
        self._next_role_id = 5000

    @property
    def member_count(self) -> int:
        return len(self.members)

    @property
    def text_channels(self) -> list[FakeChannel]:
        return [c for c in self.channels if c.type == discord.ChannelType.text]

    def add_role(
        self,
        role_id: int,
        name: str,
        position: int = 1,
        color: int = 0xFFFFFF,
        permissions: discord.Permissions | None = None,
    ) -> FakeRole:
        r = FakeRole(role_id, name, self, position=position, color=color, permissions=permissions)
        self.roles.append(r)
        return r

    async def create_role(self, *, name: str, color: discord.Color | None = None, reason: str | None = None) -> FakeRole:
        if not self.me or not self.me.guild_permissions.manage_roles:
            raise _forbidden("Missing manage_roles")
        self._next_role_id += 1
        return self.add_role(self._next_role_id, name, position=1, color=color.value if color else 0xFFFFFF)

    def add_channel(
        self,
        channel_id: int,
        name: str,
        channel_type: discord.ChannelType = discord.ChannelType.text,
        category: FakeChannel | None = None,
        position: int = 0,
        bot_permissions: discord.Permissions | None = None,
    ) -> FakeChannel:
        ch = FakeChannel(channel_id, name, self, channel_type, category, position, bot_permissions)
        self.channels.append(ch)
        return ch

    def add_member(
        self,
        user_id: int,
        name: str,
        display_name: str | None = None,
        bot: bool = False,
        roles: list[FakeRole] | None = None,
        joined_at: datetime.datetime | None = None,
    ) -> FakeMember:
        m = FakeMember(user_id, name, self, display_name=display_name, bot=bot, roles=roles, joined_at=joined_at)
        self.members.append(m)
        return m

    def get_role(self, role_id: int) -> FakeRole | None:
        return next((r for r in self.roles if r.id == role_id), None)

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return next((c for c in self.channels if c.id == channel_id), None)

    def get_channel_or_thread(self, channel_id: int) -> FakeChannel | None:
        return self.get_channel(channel_id)

    def get_member(self, user_id: int) -> FakeMember | None:
        return next((m for m in self.members if m.id == user_id), None)

    async def fetch_member(self, user_id: int) -> FakeMember:
        m = self.get_member(user_id)
        if m is None:
            raise _not_found("Unknown Member")
        return m

    async def audit_logs(self, *, action=None, limit: int = 5):
        filtered = [e for e in self.audit_entries if action is None or e.action == action]
        for entry in filtered[:limit]:
            yield entry


class FakeResponse:
    def __init__(self, interaction: "FakeInteraction"):
        self._interaction = interaction
        self._done = False
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False) -> None:
        self._done = True
        self._interaction.deferred = True
        self._interaction.deferred_ephemeral = ephemeral

    async def send_message(self, content: str | None = None, *, embed=None, file=None, view=None, ephemeral: bool = False):
        self._done = True
        payload = {"content": content, "embed": embed, "file": file, "view": view, "ephemeral": ephemeral}
        self.sent_messages.append(payload)
        self._interaction.replies.append(payload)

    async def edit_message(self, *, content=None, embed=None, view=None, attachments=None):
        self._done = True
        payload = {"content": content, "embed": embed, "view": view, "attachments": attachments}
        self.edited_messages.append(payload)
        self._interaction.edits.append(payload)


class FakeFollowup:
    def __init__(self, interaction: "FakeInteraction"):
        self._interaction = interaction

    async def send(
        self,
        content: str | None = None,
        *,
        embed=None,
        file=None,
        view=None,
        ephemeral: bool = False,
        allowed_mentions=None,
    ):
        payload = {
            "content": content,
            "embed": embed,
            "file": file,
            "view": view,
            "ephemeral": ephemeral,
            "allowed_mentions": allowed_mentions,
        }
        self._interaction.replies.append(payload)


class FakeInteraction:
    def __init__(
        self,
        guild: FakeGuild,
        user: FakeMember,
        channel: FakeChannel | None = None,
        interaction_type: discord.InteractionType = discord.InteractionType.application_command,
        data: dict[str, Any] | None = None,
    ):
        self.guild = guild
        self.guild_id = guild.id
        self.client: Any = None
        self.created_at = datetime.datetime.now(datetime.UTC)
        self.user = user
        self.channel = channel or (guild.text_channels[0] if guild.text_channels else None)
        self.channel_id = self.channel.id if self.channel else None
        self.type = interaction_type
        self.data = data or {}
        self.command: Any = None
        self.message: Any = None
        self.response = FakeResponse(self)
        self.followup = FakeFollowup(self)
        self.deferred = False
        self.deferred_ephemeral = False
        self.replies: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []

    async def edit_original_response(
        self,
        *,
        content=None,
        embed=None,
        view=None,
        attachments=None,
        allowed_mentions=None,
    ):
        payload = {
            "content": content,
            "embed": embed,
            "view": view,
            "attachments": attachments,
            "allowed_mentions": allowed_mentions,
        }
        self.edits.append(payload)


class FakeTree:
    def __init__(self):
        self.synced_calls: list[Any] = []
        self.cleared_calls: list[Any] = []
        self.copied_calls: list[Any] = []

    def copy_global_to(self, *, guild=None):
        self.copied_calls.append(guild.id if guild else None)

    def clear_commands(self, *, guild=None):
        self.cleared_calls.append(guild.id if guild else None)

    async def sync(self, *, guild=None) -> list[str]:
        self.synced_calls.append(guild.id if guild else None)
        return ["top", "me", "elites", "export", "sync", "server-analysis"]


class FakeBot:
    """In-memory IrisBot lookalike wired to real DBManager + domain services."""

    def __init__(self, db: DBManager, guild: FakeGuild, bot_owner_ids: set[int] | None = None):
        self.db = db
        self.guilds = [guild]
        self.cached_messages: list[FakeMessage] = []
        self.owner_ids = bot_owner_ids if bot_owner_ids is not None else {guild.owner_id}
        self.user = guild.me or guild.add_member(9999, "Iris", bot=True)
        guild.me = self.user
        self.http_session = None
        self.tree = FakeTree()
        self.cogs: dict[str, commands.Cog] = {}
        self.presence_history: list[discord.Activity] = []
        self.startup_reconciled: asyncio.Event | None = None

        self.activity_tracker = ActivityTracker(self)
        self.archive = ArchiveService(self)
        self.tracker = GameTracker(self.db, self)
        self.inactivity = InactivityService(self)
        self.voice_tracker = VoiceTracker(self)
        self.engine = StatsEngine(self.db, self)
        self.metadata_sync = MetadataSyncService(self)

    def is_ready(self) -> bool:
        return True

    async def wait_until_ready(self) -> None:
        return None

    async def is_owner(self, user: Any) -> bool:
        return getattr(user, "id", None) in self.owner_ids

    def get_guild(self, guild_id: int) -> FakeGuild | None:
        return next((g for g in self.guilds if g.id == guild_id), None)

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        for g in self.guilds:
            ch = g.get_channel(channel_id)
            if ch:
                return ch
        return None

    def get_user(self, user_id: int) -> FakeMember | None:
        for g in self.guilds:
            m = g.get_member(user_id)
            if m:
                return m
        return None

    def get_emoji(self, emoji_id: int) -> Any | None:
        for g in self.guilds:
            em = next((e for e in getattr(g, "emojis", ()) if getattr(e, "id", None) == emoji_id), None)
            if em is not None:
                return em
        return None

    def get_cog(self, name: str) -> commands.Cog | None:
        return self.cogs.get(name)

    async def change_presence(self, *, activity: discord.Activity) -> None:
        self.presence_history.append(activity)


def move_member_voice(
    member: FakeMember,
    channel: FakeChannel | None,
    *,
    self_mute: bool = False,
    self_deaf: bool = False,
    self_stream: bool = False,
    self_video: bool = False,
) -> tuple[FakeVoiceState, FakeVoiceState]:
    """Mutate FakeChannel.voice_members and FakeMember.voice, returning (before, after)."""
    before = member.voice or FakeVoiceState(channel=None)
    if before.channel is not None and member in before.channel.voice_members:
        before.channel.voice_members.remove(member)

    if channel is None:
        after = FakeVoiceState(channel=None)
    else:
        after = FakeVoiceState(
            channel=channel,
            self_mute=self_mute,
            self_deaf=self_deaf,
            self_stream=self_stream,
            self_video=self_video,
        )
        if member not in channel.voice_members:
            channel.voice_members.append(member)

    member.voice = after
    return before, after

