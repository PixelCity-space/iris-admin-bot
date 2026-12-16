"""Components v2 LayoutView builder for audit log cards."""

import datetime
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import discord

from iris.config import Config, Messages
from iris.utils import ensure_utc, parse_color, utc_now

_MAX_TOTAL_TEXT_CHARS = 3900


@dataclass(frozen=True, slots=True)
class LogField:
    """Represents a single titled field inside an audit log card."""

    name: str
    value: Any
    inline: bool = False


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


class LogCardView(discord.ui.LayoutView):
    """Components v2 LayoutView card for real-time audit log events."""

    def __init__(
        self,
        *,
        title: str,
        color: int | str,
        actor_name: str | None = None,
        avatar_url: str | None = None,
        fields: Sequence[LogField] = (),
        footer_text: str | None = None,
        timestamp: datetime.datetime | None = None,
    ):
        super().__init__(timeout=None)
        resolved_ts = ensure_utc(timestamp) if timestamp is not None else utc_now()

        header_lines = [title]
        if actor_name:
            header_lines.append(f"-# {actor_name}")
        header_text = _truncate("\n".join(header_lines), 600)

        footer_parts: list[str] = []
        if footer_text:
            footer_parts.append(footer_text)
        footer_parts.append(f"<t:{int(resolved_ts.timestamp())}:f>")
        footer_line = _truncate(f"-# {' • '.join(footer_parts)}", 200)

        body_blocks = self._format_field_blocks(
            fields,
            budget=max(200, _MAX_TOTAL_TEXT_CHARS - len(header_text) - len(footer_line)),
        )

        container_items: list[discord.ui.Item] = []
        if avatar_url:
            container_items.append(
                discord.ui.Section(
                    header_text,
                    accessory=discord.ui.Thumbnail(avatar_url),
                )
            )
        else:
            container_items.append(discord.ui.TextDisplay(header_text))

        if body_blocks:
            container_items.append(discord.ui.Separator())
            for block in body_blocks:
                container_items.append(discord.ui.TextDisplay(block))

        container_items.append(discord.ui.Separator())
        container_items.append(discord.ui.TextDisplay(footer_line))

        accent = discord.Color(parse_color(color, Config.COLOR_PRIMARY))
        self.add_item(discord.ui.Container(*container_items, accent_color=accent))

    @staticmethod
    def _format_field_blocks(fields: Sequence[LogField], *, budget: int) -> list[str]:
        """Group consecutive inline fields and fit all blocks within Discord's v2 character budget."""
        raw_blocks: list[str] = []
        inline_buf: list[str] = []

        for field in fields:
            val_str = str(field.value)
            if field.inline:
                inline_buf.append(f"**{field.name}:** {val_str}")
            else:
                if inline_buf:
                    raw_blocks.append(" • ".join(inline_buf))
                    inline_buf.clear()
                raw_blocks.append(f"**{field.name}**\n{val_str}")

        if inline_buf:
            raw_blocks.append(" • ".join(inline_buf))

        if not raw_blocks:
            return []

        total_len = sum(len(b) for b in raw_blocks)
        if total_len <= budget:
            return raw_blocks

        # Distribute budget evenly enough to preserve short blocks while trimming oversized diffs.
        per_block_cap = max(80, budget // len(raw_blocks))
        fitted: list[str] = []
        remaining = budget
        for idx, block in enumerate(raw_blocks):
            blocks_left = len(raw_blocks) - idx
            allowed = max(1, min(per_block_cap if len(block) > per_block_cap else len(block), remaining - (blocks_left - 1)))
            if idx == len(raw_blocks) - 1:
                allowed = max(1, remaining)
            trimmed = _truncate(block, allowed)
            fitted.append(trimmed)
            remaining -= len(trimmed)
        return fitted


def build_member_log_card(
    member,
    title: str,
    color: int | str,
    fields: Sequence[LogField] = (),
) -> LogCardView:
    """Build an audit log card for a Discord guild member or user."""
    return LogCardView(
        title=title,
        color=color,
        actor_name=f"@{member.name}",
        avatar_url=member.display_avatar.url,
        fields=fields,
        footer_text=Messages.LOG_FOOTER_USER_ID.format(id=member.id),
        timestamp=utc_now(),
    )


def build_actor_log_card(
    user,
    title: str,
    color: int | str,
    fields: Sequence[LogField] = (),
) -> LogCardView:
    """Build an audit log card for an optional moderator/actor user."""
    return LogCardView(
        title=title,
        color=color,
        actor_name=f"@{user.name}" if user else None,
        avatar_url=user.display_avatar.url if user else None,
        fields=fields,
        footer_text=Messages.LOG_FOOTER_USER_ID.format(id=user.id) if user else None,
        timestamp=utc_now(),
    )


def build_archived_log_card(
    archive_msg: dict,
    title: str,
    color: int | str,
    fields: Sequence[LogField] = (),
    *,
    user=None,
    fallback_message_id: int | None = None,
) -> LogCardView:
    """Build an audit log card from an archived message snapshot."""
    uid = archive_msg.get("user_id")
    username = archive_msg.get("username")
    actor_name: str | None = None
    avatar_url: str | None = None
    footer_text: str | None = None

    if username:
        if user is not None:
            actor_name = f"@{user.name}"
            avatar_url = user.display_avatar.url
        else:
            actor_name = f"@{username}"
        if uid is not None:
            footer_text = Messages.LOG_FOOTER_USER_ID.format(id=int(uid))
    elif fallback_message_id is not None:
        footer_text = Messages.LOG_FOOTER_MSG_ID.format(id=fallback_message_id)

    return LogCardView(
        title=title,
        color=color,
        actor_name=actor_name,
        avatar_url=avatar_url,
        fields=fields,
        footer_text=footer_text,
        timestamp=utc_now(),
    )

