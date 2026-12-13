"""Stateful in-memory PostgreSQL + Discord guild E2E harness for Iris."""

from contextlib import asynccontextmanager
import datetime
import re
import sqlite3
from types import SimpleNamespace
from typing import Any

import discord
from discord.ext import commands

from iris.config import Config
from iris.db import DBManager
from iris.db.schema import ensure_schema
from iris.services.game_tracker import GameTracker
from iris.services.inactivity import InactivityService
from iris.services.stats import StatsEngine
from iris.services.voice_tracker import VoiceTracker

_DT_COLUMNS = {
    "last_active",
    "returned_at",
    "joined_at",
    "start_time",
    "end_time",
    "timestamp",
    "last_played",
    "started_at",
}
_DATE_COLUMNS = {"win_date", "date", "MAX(win_date)"}

_PLACEHOLDER_RE = re.compile(r"\$(\d+)(?:::[a-zA-Z0-9_\[\]]+)?")
_ANY_RE = re.compile(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*ANY\(\$(\d+)(?:::[a-zA-Z0-9_\[\]]+)?\)")


def _parse_temporal(col: str, val: Any) -> Any:
    if not isinstance(val, str):
        return val
    if col in _DATE_COLUMNS:
        try:
            return datetime.date.fromisoformat(val[:10])
        except ValueError:
            return val
    if col in _DT_COLUMNS:
        try:
            return datetime.datetime.fromisoformat(val)
        except ValueError:
            return val
    return val


def _bind_param(val: Any) -> Any:
    if isinstance(val, datetime.datetime):
        return val.isoformat(sep=" ")
    if isinstance(val, datetime.date):
        return val.isoformat()
    if isinstance(val, bool):
        return 1 if val else 0
    return val


class InMemoryRecord:
    """Mimics asyncpg.Record: __iter__ yields values, keys() yields column names, [] accepts str or int."""

    def __init__(self, columns: list[str], values: tuple[Any, ...]):
        self._columns = list(columns)
        self._values = tuple(_parse_temporal(col, val) for col, val in zip(columns, values, strict=True))
        self._map = dict(zip(columns, self._values, strict=True))

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def keys(self):
        return self._columns

    def values(self):
        return self._values

    def items(self):
        return zip(self._columns, self._values, strict=True)

    def get(self, key: str, default: Any = None) -> Any:
        return self._map.get(key, default)


def _extract_dml_cte_statements(sql: str) -> list[str] | None:
    """Split Postgres `WITH a AS (INSERT ...), b AS (INSERT ...) SELECT 1` into sequential statements."""
    stripped = sql.strip()
    if not stripped.upper().startswith("WITH "):
        return None
    if not re.search(r"AS\s*\(\s*(?:INSERT|UPDATE|DELETE)\b", stripped, re.I):
        return None

    stmts: list[str] = []
    idx = 4
    n = len(stripped)
    while idx < n:
        as_match = re.search(r"\bAS\s*\(", stripped[idx:], re.I)
        if not as_match:
            break
        open_paren = idx + as_match.end() - 1
        depth = 0
        pos = open_paren
        in_str = False
        while pos < n:
            ch = stripped[pos]
            if ch == "'":
                if pos + 1 < n and stripped[pos + 1] == "'":
                    pos += 2
                    continue
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
            pos += 1
        stmts.append(stripped[open_paren + 1 : pos].strip())
        idx = pos + 1
        tail = stripped[idx:].lstrip()
        if not tail.startswith(","):
            break
    return stmts if stmts else None


def _translate_sql(sql: str, args: tuple[Any, ...], sqlite_conn: sqlite3.Connection) -> tuple[str | None, list[Any]]:
    """Translate PostgreSQL SQL and $N positional args to SQLite SQL + ? params."""
    s = sql.strip()

    if re.match(r"ALTER\s+TABLE\s+voice_sessions\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+is_streaming", s, re.I):
        cols = {r[1] for r in sqlite_conn.execute("PRAGMA table_info(voice_sessions)").fetchall()}
        if "is_streaming" in cols:
            return None, []
        return "ALTER TABLE voice_sessions ADD COLUMN is_streaming BOOLEAN", []

    if re.match(r"ALTER\s+TABLE\s+voice_sessions\s+ALTER\s+COLUMN\s+is_streaming", s, re.I):
        return None, []

    s = re.sub(r"\bSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", s, flags=re.I)
    s = re.sub(r"\bBIGINT\b", "INTEGER", s, flags=re.I)
    s = re.sub(
        r"EXTRACT\s*\(\s*DOW\s+FROM\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\)",
        r"CAST(strftime('%w', \1) AS INTEGER)",
        s,
        flags=re.I,
    )
    s = re.sub(
        r"EXTRACT\s*\(\s*HOUR\s+FROM\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\)",
        r"CAST(strftime('%H', \1) AS INTEGER)",
        s,
        flags=re.I,
    )

    extra_in_params: list[tuple[int, list[Any]]] = []

    def _replace_any(m: re.Match) -> str:
        col = m.group(1)
        p_idx = int(m.group(2)) - 1
        items = list(args[p_idx] or [])
        if not items:
            return "0 = 1"
        token = f"__ANY_PLACEHOLDER_{len(extra_in_params)}__"
        extra_in_params.append((len(extra_in_params), items))
        return f"{col} IN ({token})"

    s = _ANY_RE.sub(_replace_any, s)

    params: list[Any] = []
    out_parts: list[str] = []
    i = 0
    n = len(s)
    in_str = False
    while i < n:
        ch = s[i]
        if ch == "'":
            out_parts.append(ch)
            if i + 1 < n and s[i + 1] == "'":
                out_parts.append("'")
                i += 2
                continue
            in_str = not in_str
            i += 1
            continue
        if not in_str:
            any_tok = re.match(r"__ANY_PLACEHOLDER_(\d+)__", s[i:])
            if any_tok:
                slot = int(any_tok.group(1))
                vals = extra_in_params[slot][1]
                out_parts.append(", ".join("?" for _ in vals))
                params.extend(_bind_param(v) for v in vals)
                i += len(any_tok.group(0))
                continue
            pm = _PLACEHOLDER_RE.match(s[i:])
            if pm:
                p_idx = int(pm.group(1)) - 1
                out_parts.append("?")
                params.append(_bind_param(args[p_idx]))
                i += len(pm.group(0))
                continue
        out_parts.append(ch)
        i += 1

    return "".join(out_parts), params


class InMemoryConnection:
    """Asyncpg-compatible connection backed by an in-memory SQLite database."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    async def execute(self, sql: str, *args) -> str:
        dml_ctes = _extract_dml_cte_statements(sql)
        if dml_ctes is not None:
            for stmt in dml_ctes:
                translated, params = _translate_sql(stmt, args, self._conn)
                if translated:
                    self._conn.execute(translated, params)
            self._conn.commit()
            return "SELECT 1"

        translated, params = _translate_sql(sql, args, self._conn)
        if translated is None:
            return "OK"
        cur = self._conn.execute(translated, params)
        self._conn.commit()
        if translated.lstrip().upper().startswith("DELETE"):
            return f"DELETE {cur.rowcount}"
        return f"OK {cur.rowcount}"

    async def executemany(self, sql: str, records: list[tuple]) -> None:
        for rec in records:
            translated, params = _translate_sql(sql, rec, self._conn)
            if translated:
                self._conn.execute(translated, params)
        self._conn.commit()

    async def fetch(self, sql: str, *args) -> list[InMemoryRecord]:
        translated, params = _translate_sql(sql, args, self._conn)
        if translated is None:
            return []
        cur = self._conn.execute(translated, params)
        cols = [desc[0] for desc in cur.description] if cur.description else []
        rows = [InMemoryRecord(cols, row) for row in cur.fetchall()]
        self._conn.commit()
        return rows

    async def fetchrow(self, sql: str, *args) -> InMemoryRecord | None:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql: str, *args) -> Any:
        row = await self.fetchrow(sql, *args)
        return row[0] if row else None


class InMemoryPostgresPool:
    """Asyncpg-compatible pool owning a persistent :memory: SQLite connection."""

    def __init__(self):
        self.sqlite_conn = sqlite3.connect(":memory:", check_same_thread=False)

    @asynccontextmanager
    async def acquire(self):
        yield InMemoryConnection(self.sqlite_conn)

    async def close(self) -> None:
        self.sqlite_conn.close()


async def create_in_memory_db() -> DBManager:
    """Create a real DBManager wired to an in-memory SQL database with full schema."""
    db = DBManager("postgresql://in-memory/test")
    db.pool = InMemoryPostgresPool()
    async with db.pool.acquire() as conn:
        await ensure_schema(conn)
    return db


def _forbidden(reason: str = "Missing Permissions") -> discord.Forbidden:
    resp = SimpleNamespace(status=403, reason=reason)
    return discord.Forbidden(resp, reason)


def _not_found(reason: str = "Unknown Message") -> discord.NotFound:
    resp = SimpleNamespace(status=404, reason=reason)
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
    ):
        self.channel = channel
        self.self_mute = self_mute
        self.mute = mute
        self.self_deaf = self_deaf
        self.deaf = deaf
        self.self_stream = self_stream
        self.self_video = self_video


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
        self.joined_at = joined_at or datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)
        self.created_at = created_at or datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)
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
        channel: "FakeChannel",
        author: FakeMember,
        content: str = "",
        attachments: list[Any] | None = None,
        embeds: list[discord.Embed] | None = None,
        view: Any = None,
        files: list[discord.File] | None = None,
        created_at: datetime.datetime | None = None,
        msg_type: discord.MessageType = discord.MessageType.default,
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
        self.created_at = created_at or datetime.datetime.now(datetime.timezone.utc)
        self.type = msg_type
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
        self.reactions_added.append(str(emoji))
        self.reactions.append(FakeReaction(str(emoji)))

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

    async def send(self, content: str | None = None, *, embed=None, file=None, view=None) -> FakeMessage:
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
        self.user = user
        self.channel = channel or (guild.text_channels[0] if guild.text_channels else None)
        self.channel_id = self.channel.id if self.channel else None
        self.type = interaction_type
        self.data = data or {}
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

        self.tracker = GameTracker(self.db, self)
        self.inactivity = InactivityService(self)
        self.voice_tracker = VoiceTracker(self)
        self.engine = StatsEngine(self.db, self)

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


def apply_default_test_config(monkeypatch, guild: FakeGuild) -> dict[str, Any]:
    """Configure deterministic IDs/thresholds matching an in-memory guild."""
    ch_general = guild.add_channel(1001, "general")
    ch_excluded = guild.add_channel(1002, "bot-spam")
    ch_admin = guild.add_channel(1003, "admin")
    ch_logs = guild.add_channel(1004, "audit-logs")
    ch_welcome = guild.add_channel(1005, "welcome")
    ch_boost = guild.add_channel(1006, "boosts")
    ch_voice1 = guild.add_channel(2001, "Voice-1", channel_type=discord.ChannelType.voice)
    ch_voice2 = guild.add_channel(2002, "Voice-2", channel_type=discord.ChannelType.voice)
    ch_afk = guild.add_channel(2003, "AFK", channel_type=discord.ChannelType.voice)
    guild.afk_channel = ch_afk

    r_s1 = guild.add_role(3001, "Stage 1", position=2)
    r_s2 = guild.add_role(3002, "Stage 2", position=2)
    r_basic = guild.add_role(3003, "Basic Member", position=2)
    r_excluded_basic = guild.add_role(3004, "Special Exempt", position=2)
    r_bot_top = guild.add_role(3090, "Iris Bot Role", position=50, permissions=discord.Permissions.all())
    guild.me = guild.add_member(9999, "Iris", bot=True, roles=[guild.default_role, r_bot_top])

    monkeypatch.setattr(Config, "GUILD_ID", guild.id)
    monkeypatch.setattr(Config, "ADMIN_CHANNEL_ID", ch_admin.id)
    monkeypatch.setattr(Config, "AFK_CHANNEL_ID", ch_afk.id)
    monkeypatch.setattr(Config, "EXCLUDED_CHANNELS", [ch_excluded.id])
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", r_s1.id)
    monkeypatch.setattr(Config, "STAGE_2_ROLE_ID", r_s2.id)
    monkeypatch.setattr(Config, "ELITE_EXCLUDE_ROLE_ID", r_s1.id)
    monkeypatch.setattr(Config, "BASIC_MEMBER_ROLE_ID", r_basic.id)
    monkeypatch.setattr(Config, "ROLE_SYNC", {})
    monkeypatch.setattr(Config, "BASIC_MEMBER_EXCLUDED_ROLES", [r_excluded_basic.id])
    monkeypatch.setattr(Config, "BASIC_MEMBER_THRESHOLD_MINS", 15)
    monkeypatch.setattr(Config, "STAGE_1_DAYS", 14)
    monkeypatch.setattr(Config, "STAGE_2_GRACE_DAYS", 7)
    monkeypatch.setattr(Config, "INACTIVE_GAME_DAYS", 30)
    monkeypatch.setattr(Config, "SOCIAL_STATS_DAYS", 30)
    monkeypatch.setattr(Config, "ELITE_WIN_THRESHOLD", 5)
    monkeypatch.setattr(Config, "VARIETY_MIN_MINUTES", 30)
    monkeypatch.setattr(Config, "GAME_ROLE_PREFIX", "")
    monkeypatch.setattr(Config, "DEFAULT_GAMES", {"World of Warcraft": "WoW", "Dota": "Dota2", "Stellaris": "Stellaris"})
    monkeypatch.setattr(Config, "USER_MAPPING", {})
    monkeypatch.setattr(Config, "LEADERBOARD_LIMIT", 10)
    monkeypatch.setattr(Config, "REPORT_LOG_LIMIT", 300)

    def _safe_update_elite_roles(updates: dict[str, int]) -> bool:
        for key, role_id in updates.items():
            if key in Config.ELITE_ROLES and isinstance(Config.ELITE_ROLES[key], dict):
                Config.ELITE_ROLES[key]["role_id"] = role_id
        return True

    def _safe_update_bot_roles(updates: dict[str, int]) -> bool:
        key_to_attr = {
            "stage_1": "STAGE_1_ROLE_ID",
            "stage_2": "STAGE_2_ROLE_ID",
            "basic_member": "BASIC_MEMBER_ROLE_ID",
        }
        for key, role_id in updates.items():
            attr = key_to_attr.get(key)
            if attr:
                setattr(Config, attr, role_id)
        return True

    monkeypatch.setattr(Config, "update_elite_role_ids", _safe_update_elite_roles)
    monkeypatch.setattr(Config, "update_bot_role_ids", _safe_update_bot_roles)
    monkeypatch.setattr(Config, "WELCOME", {
        "enabled": True,
        "mode": "image",
        "channel_id": ch_welcome.id,
        "greeting": "Welcome {user.mention} to {guild.name}!",
        "card_main_text": "{user.name} joined!",
        "card_sub_text": "Member #{member_count}",
        "images": ["0c0d10"],
        "card_width": 1100,
        "card_height": 500,
    })
    monkeypatch.setattr(Config, "LEAVE", {
        "enabled": True,
        "mode": "embed",
        "channel_id": ch_welcome.id,
        "title": "Goodbye",
        "description": "{user.name} left.",
        "color": "0xED4245",
        "images": ["0c0d10"],
    })
    monkeypatch.setattr(Config, "BOOST", {
        "enabled": True,
        "mode": "image",
        "channel_id": ch_boost.id,
        "greeting": "Boost by {user.mention}!",
        "card_main_text": "{user.name} boosted!",
        "card_sub_text": "Boost #{boost_count}",
        "images": ["assets/images/boost_bg.png"],
        "card_width": 1100,
        "card_height": 500,
    })
    monkeypatch.setattr(Config, "LOGGING", {
        "enabled": True,
        "global_channel_id": ch_logs.id,
        "log_self": False,
        "log_bots": False,
        "archive": {
            "enabled": True,
            "retention_days": 30,
            "historical_sync": {"enabled": True, "delay_seconds": 10, "batch_size": 100},
        },
        "events": {
            k: {"enabled": True, "channel_id": None}
            for k in (
                "message_delete", "message_edit", "member_join", "member_leave",
                "member_ban", "member_unban", "member_update",
                "role_create", "role_delete", "role_update",
                "emoji_create", "emoji_delete", "emoji_update",
                "channel_create", "channel_delete", "channel_update",
                "voice_join", "voice_leave", "voice_switch", "command_logs",
            )
        },
    })

    return {
        "general": ch_general,
        "excluded": ch_excluded,
        "admin": ch_admin,
        "logs": ch_logs,
        "welcome": ch_welcome,
        "boost": ch_boost,
        "voice1": ch_voice1,
        "voice2": ch_voice2,
        "afk": ch_afk,
        "r_s1": r_s1,
        "r_s2": r_s2,
        "r_basic": r_basic,
        "r_exempt": r_excluded_basic,
        "r_bot_top": r_bot_top,
    }
