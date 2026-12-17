"""Structured JSON server snapshot builder for owner exports."""

import asyncio
import datetime
import json
import math
from collections import Counter
from typing import Any

import discord

from iris.config import Config, log
from iris.utils import ensure_utc, utc_now

EXPORT_SECTIONS = ("all", "server", "members", "games", "logs")

_ELEVATED_PERMISSIONS = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "kick_members",
    "ban_members",
    "manage_messages",
    "mention_everyone",
    "view_audit_log",
)

_STAGE_PRIORITY = {"stage_2": 0, "stage_1": 1, "normal": 2}


def _iso_or_none(ts: datetime.datetime | datetime.date | None) -> str | None:
    if ts is None:
        return None
    if isinstance(ts, datetime.datetime):
        return ensure_utc(ts).isoformat()
    return ts.isoformat()


def _resolve_member_name(guild: "discord.Guild | _GuildExportSnapshot", user_id: int) -> str | None:
    member = guild.get_member(user_id)
    return member.display_name if member else None


class _GuildExportSnapshot:
    """Thread-safe shallow snapshot of guild roles, channels, and members captured on the event loop."""

    def __init__(self, guild: discord.Guild):
        self.id = guild.id
        self.name = guild.name
        self.member_count = guild.member_count
        self.default_role = guild.default_role
        self.roles = list(guild.roles)
        self.channels = list(guild.channels)
        self.members = list(guild.members)
        self._roles_by_id = {r.id: r for r in self.roles}
        self._channels_by_id = {c.id: c for c in self.channels}
        self._members_by_id = {m.id: m for m in self.members}

    def get_role(self, role_id: int):
        return self._roles_by_id.get(role_id)

    def get_channel(self, channel_id: int):
        return self._channels_by_id.get(channel_id)

    def get_member(self, user_id: int):
        return self._members_by_id.get(user_id)


def _is_custom_role(target: Any, default_role: Any) -> bool:
    """Return True for non-default guild roles (supports discord.Role and duck-typed test doubles)."""
    return target != default_role and hasattr(target, "is_default") and not target.is_default()


def build_server_section(guild: discord.Guild | _GuildExportSnapshot) -> tuple[dict[str, Any], dict[str, int]]:
    """Build structured role and channel metadata for the guild."""
    role_explicit_channels: dict[int, list[str]] = {}
    for ch in guild.channels:
        is_voice = getattr(ch, "type", None) in (discord.ChannelType.voice, discord.ChannelType.stage_voice)
        for target, ow in ch.overwrites.items():
            if _is_custom_role(target, guild.default_role) and (
                ow.view_channel is True or (ow.connect is True and is_voice)
            ):
                role_explicit_channels.setdefault(target.id, []).append(f"#{ch.name}")

    role_member_counts: Counter[int] = Counter()
    for member in guild.members:
        for role in member.roles:
            role_member_counts[role.id] += 1

    roles_sorted = sorted(guild.roles, key=lambda r: r.position, reverse=True)
    roles_out: list[dict[str, Any]] = []
    for role in roles_sorted:
        if role.is_default():
            continue
        elevated = [
            perm for perm in _ELEVATED_PERMISSIONS if getattr(role.permissions, perm, False)
        ]
        roles_out.append({
            "id": role.id,
            "name": role.name,
            "position": role.position,
            "color": f"#{role.color.value:06x}",
            "member_count": role_member_counts.get(role.id, 0),
            "is_admin": role.permissions.administrator,
            "elevated_permissions": elevated,
            "explicit_channel_access": role_explicit_channels.get(role.id, []),
        })

    channels_sorted = sorted(
        guild.channels,
        key=lambda c: (
            c.position
            if isinstance(c, discord.CategoryChannel)
            else (c.category.position if c.category else -1),
            0 if isinstance(c, discord.CategoryChannel) else 1,
            c.position,
        ),
    )
    channels_out: list[dict[str, Any]] = []
    for ch in channels_sorted:
        is_public = ch.permissions_for(guild.default_role).view_channel
        allowed_roles = (
            []
            if is_public
            else [
                {"id": target.id, "name": getattr(target, "name", str(target.id))}
                for target, ow in ch.overwrites.items()
                if _is_custom_role(target, guild.default_role) and ow.view_channel is True
            ]
        )
        channels_out.append({
            "id": ch.id,
            "name": ch.name,
            "type": str(ch.type),
            "category": {"id": ch.category.id, "name": ch.category.name} if ch.category else None,
            "visibility": "public" if is_public else "private",
            "allowed_roles": allowed_roles,
        })

    return (
        {"roles": roles_out, "channels": channels_out},
        {"roles": len(roles_out), "channels": len(channels_out)},
    )


def build_members_section(
    guild: discord.Guild | _GuildExportSnapshot,
    guild_data: dict[int, dict[str, Any]],
    active_sessions: dict[tuple[int, int], Any] | None = None,
    now: datetime.datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Build per-member activity and inactivity stage snapshots."""
    now = now or utc_now()
    sessions = active_sessions or {}
    r1 = guild.get_role(Config.STAGE_1_ROLE_ID)
    r2 = guild.get_role(Config.STAGE_2_ROLE_ID)

    members_out: list[dict[str, Any]] = []
    stage_counts = {"stage_1": 0, "stage_2": 0}

    for m in guild.members:
        if m.bot:
            continue
        main_id = Config.get_main_id(m.id)
        data = guild_data.get(main_id)
        if not data:
            continue

        voice_mins = float(data["voice_minutes"])
        sess = sessions.get((guild.id, main_id))
        if sess is not None:
            voice_mins += max(0.0, (now - ensure_utc(sess.started_at)).total_seconds() / 60)

        stage = "normal"
        if r1 and r1 in m.roles:
            stage = "stage_1"
            stage_counts["stage_1"] += 1
        elif r2 and r2 in m.roles:
            stage = "stage_2"
            stage_counts["stage_2"] += 1

        days_until_s1: int | None = None
        days_s2_grace: int | None = None
        last_active = data.get("last_active")
        returned_at = data.get("returned_at")

        if stage == "stage_2" and isinstance(returned_at, datetime.datetime):
            diff = (now - ensure_utc(returned_at)).total_seconds()
            days_s2_grace = max(0, math.ceil((Config.STAGE_2_GRACE_DAYS * 86400 - diff) / 86400))
        elif stage == "normal" and isinstance(last_active, datetime.datetime):
            diff = (now - ensure_utc(last_active)).total_seconds()
            days_until_s1 = max(0, math.ceil((Config.STAGE_1_DAYS * 86400 - diff) / 86400))

        members_out.append({
            "user_id": m.id,
            "name": m.name,
            "display_name": m.display_name,
            "is_alt": main_id != m.id,
            "main_user_id": main_id,
            "stage": stage,
            "days_until_stage_1": days_until_s1,
            "days_remaining_stage_2_grace": days_s2_grace,
            "last_active": _iso_or_none(last_active),
            "stats": {
                "messages": int(data["message_count"]),
                "reactions": int(data["reaction_count"]),
                "voice_minutes": round(voice_mins, 1),
            },
        })

    members_out.sort(
        key=lambda item: (
            _STAGE_PRIORITY.get(item["stage"], 9),
            item["last_active"] or "",
            item["display_name"].lower(),
        )
    )
    return members_out, {
        "members_tracked": len(members_out),
        "stage_1": stage_counts["stage_1"],
        "stage_2": stage_counts["stage_2"],
    }


_EXPORT_GAME_TOP_PLAYERS_LIMIT = 25


def build_games_section(
    guild: discord.Guild | _GuildExportSnapshot,
    tracked_games: dict[str, str],
    monthly_stats: list[Any],
    alltime_stats: list[Any],
    player_rows: list[Any],
) -> tuple[dict[str, Any], dict[str, int]]:
    """Build tracked game rules, popularity metrics, and per-game player breakdowns."""
    players_by_game: dict[str, list[dict[str, Any]]] = {}
    for row in player_rows:
        game_players = players_by_game.setdefault(row["role_name"], [])
        if len(game_players) >= _EXPORT_GAME_TOP_PLAYERS_LIMIT:
            continue
        uid = row["user_id"]
        game_players.append({
            "user_id": uid,
            "display_name": _resolve_member_name(guild, uid),
            "minutes": round(float(row["total_minutes"]), 1),
            "last_played": _iso_or_none(row["last_played"]),
        })

    tracked_out = [
        {
            "search_name": sub,
            "role_suffix": suf,
            "role_name": f"{Config.GAME_ROLE_PREFIX}{suf}",
        }
        for sub, suf in sorted(tracked_games.items(), key=lambda kv: kv[0].lower())
    ]

    monthly_out = [
        {
            "name": row["display_name"],
            "players": int(row["user_count"]),
            "total_minutes": round(float(row["total_minutes"]), 1),
        }
        for row in monthly_stats
    ]

    alltime_out = [
        {
            "name": row["display_name"],
            "players": int(row["user_count"]),
            "total_minutes": round(float(row["total_minutes"]), 1),
            "top_players": players_by_game.get(row["display_name"], []),
        }
        for row in alltime_stats
    ]

    return (
        {
            "tracked_rules": tracked_out,
            "popularity_monthly": monthly_out,
            "popularity_alltime": alltime_out,
        },
        {
            "tracked_games": len(tracked_out),
            "games_monthly": len(monthly_out),
            "games_alltime": len(alltime_out),
        },
    )


def build_logs_section(
    guild: discord.Guild | _GuildExportSnapshot,
    streams: list[Any],
    membership: list[Any],
    game_roles: list[Any],
) -> tuple[dict[str, Any], dict[str, int]]:
    """Build recent stream, membership, and game-role history logs."""
    streams_out = []
    for user_id, start_time, duration, detail, channel_id in streams:
        ch = guild.get_channel(channel_id) if channel_id else None
        streams_out.append({
            "timestamp": _iso_or_none(start_time),
            "user_id": user_id,
            "display_name": _resolve_member_name(guild, user_id),
            "channel_id": channel_id,
            "channel_name": ch.name if ch else None,
            "duration_minutes": round(float(duration), 1),
            "detail": detail,
        })

    membership_out = [
        {
            "timestamp": _iso_or_none(ts),
            "user_id": uid,
            "display_name": _resolve_member_name(guild, uid),
            "action": action,
        }
        for uid, action, ts in membership
    ]

    game_roles_out = [
        {
            "timestamp": _iso_or_none(ts),
            "user_id": uid,
            "display_name": _resolve_member_name(guild, uid),
            "action": action,
            "role_name": role_name,
        }
        for uid, role_name, action, ts in game_roles
    ]

    return (
        {
            "streams": streams_out,
            "membership": membership_out,
            "game_roles": game_roles_out,
        },
        {
            "streams": len(streams_out),
            "membership_logs": len(membership_out),
            "game_role_logs": len(game_roles_out),
        },
    )


class ServerExporter:
    """Collects guild diagnostics and builds structured JSON exports."""

    def __init__(self, db, voice_tracker=None, activity_buffer=None):
        self.db = db
        self.voice_tracker = voice_tracker
        self.activity_buffer = activity_buffer

    async def _prepare_export_inputs(
        self,
        guild: discord.Guild,
        section: str = "all",
        days: int = 30,
    ) -> tuple[_GuildExportSnapshot, dict[str, Any], set[str], dict[str, Any], dict[tuple[int, int], Any], datetime.datetime]:
        if section not in EXPORT_SECTIONS:
            raise ValueError(f"Unsupported export section: {section!r} (expected one of {EXPORT_SECTIONS})")
        if days <= 0:
            raise ValueError(f"Export days must be positive, got {days!r}")
        now = utc_now()
        include: set[str] = set(EXPORT_SECTIONS[1:]) if section == "all" else {section}

        meta: dict[str, Any] = {
            "schema_version": 1,
            "generated_at": now.isoformat(),
            "section": section,
            "guild": {
                "id": guild.id,
                "name": guild.name,
                "member_count": guild.member_count,
            },
            "summary": {},
        }
        if "logs" in include:
            meta["logs_days"] = days
        payload: dict[str, Any] = {"meta": meta}

        if include == {"server"}:
            return _GuildExportSnapshot(guild), payload, include, {}, {}, now

        if "members" in include and self.activity_buffer is not None and self.activity_buffer.has_pending:
            flushed = await self.activity_buffer.flush()
            if not flushed:
                raise RuntimeError(f"Failed to flush pending activity buffer before exporting guild={guild.id}")

        log.info(f"Building server export: guild={guild.id}, section={section}, days={days}")

        # Fetch all needed database datasets concurrently across requested sections.
        tasks: dict[str, Any] = {}
        if "members" in include:
            tasks["guild_data"] = self.db.activity.get_guild_export_users(guild.id)
        if "games" in include:
            tasks["monthly_stats"] = self.db.games.get_game_stats_report(guild.id, "monthly")
            tasks["alltime_stats"] = self.db.games.get_game_stats_report(guild.id, "alltime")
            tasks["player_rows"] = self.db.games.get_all_game_players(
                guild.id, limit_per_game=_EXPORT_GAME_TOP_PLAYERS_LIMIT
            )
        if "logs" in include:
            limit = Config.REPORT_LOG_LIMIT
            tasks["streams"] = self.db.voice.get_stream_history(guild.id, days=days, limit=limit)
            tasks["membership"] = self.db.history.get_membership_logs(guild.id, limit=limit)
            tasks["game_roles"] = self.db.history.get_role_history(guild.id, limit=limit)

        results: dict[str, Any] = {}
        if tasks:
            keys = list(tasks.keys())
            values = await asyncio.gather(*tasks.values())
            results = dict(zip(keys, values, strict=True))

        active_sessions = dict(self.voice_tracker.active_sessions) if self.voice_tracker else {}
        guild_snap = _GuildExportSnapshot(guild)
        return guild_snap, payload, include, results, active_sessions, now

    async def build_export(
        self,
        guild: discord.Guild,
        section: str = "all",
        days: int = 30,
    ) -> dict[str, Any]:
        """Build the JSON-serializable export payload for the requested section."""
        guild_snap, payload, include, results, active_sessions, now = await self._prepare_export_inputs(
            guild, section=section, days=days
        )
        return await asyncio.to_thread(
            self._assemble_payload,
            guild_snap,
            payload,
            include,
            results,
            active_sessions,
            now,
        )

    @staticmethod
    def _assemble_payload(
        guild: discord.Guild | _GuildExportSnapshot,
        payload: dict[str, Any],
        include: set[str],
        results: dict[str, Any],
        active_sessions: dict[tuple[int, int], Any],
        now: datetime.datetime,
    ) -> dict[str, Any]:
        summary: dict[str, int] = payload["meta"]["summary"]

        if "server" in include:
            server_data, server_counts = build_server_section(guild)
            payload["server"] = server_data
            summary.update(server_counts)

        if "members" in include:
            members_data, member_counts = build_members_section(
                guild,
                results["guild_data"],
                active_sessions=active_sessions,
                now=now,
            )
            payload["members"] = members_data
            summary.update(member_counts)

        if "games" in include:
            games_data, game_counts = build_games_section(
                guild,
                Config.DEFAULT_GAMES,
                results["monthly_stats"],
                results["alltime_stats"],
                results["player_rows"],
            )
            payload["games"] = games_data
            summary.update(game_counts)

        if "logs" in include:
            logs_data, log_counts = build_logs_section(
                guild,
                results["streams"],
                results["membership"],
                results["game_roles"],
            )
            payload["logs"] = logs_data
            summary.update(log_counts)

        return payload

    @classmethod
    def _assemble_and_serialize(
        cls,
        guild: discord.Guild | _GuildExportSnapshot,
        payload: dict[str, Any],
        include: set[str],
        results: dict[str, Any],
        active_sessions: dict[tuple[int, int], Any],
        now: datetime.datetime,
    ) -> tuple[dict[str, Any], str]:
        assembled = cls._assemble_payload(guild, payload, include, results, active_sessions, now)
        return assembled, cls.to_json_text(assembled)

    async def build_export_with_json(
        self,
        guild: discord.Guild,
        section: str = "all",
        days: int = 30,
    ) -> tuple[dict[str, Any], str]:
        """Build export payload and serialize JSON off the event loop in one thread hop."""
        guild_snap, payload, include, results, active_sessions, now = await self._prepare_export_inputs(
            guild, section=section, days=days
        )
        payload_out, json_text = await asyncio.to_thread(
            self._assemble_and_serialize,
            guild_snap,
            payload,
            include,
            results,
            active_sessions,
            now,
        )
        log.debug(
            f"Completed server export: guild={guild.id}, section={section}, "
            f"summary={payload_out['meta']['summary']}"
        )
        return payload_out, json_text

    @staticmethod
    def to_json_text(payload: dict[str, Any]) -> str:
        return json.dumps(payload, indent=2, ensure_ascii=False)
