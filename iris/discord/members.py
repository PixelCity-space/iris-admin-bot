"""Discord guild member and alt-account resolution helpers."""

import discord

from iris.config import Config


def get_linked_accounts(
    guild: discord.Guild,
    main_id: int,
    member: discord.Member | None = None,
) -> list[discord.Member]:
    """Resolve all non-bot guild members linked to main_id in O(1) via guild.get_member."""
    linked_ids = Config.get_linked_user_ids(main_id)
    if len(linked_ids) == 1 and member is not None and member.id == main_id:
        return [member]
    resolved = [m for uid in linked_ids if (m := guild.get_member(uid)) is not None and not m.bot]
    if resolved:
        return resolved
    return [member] if member is not None and not member.bot else []

