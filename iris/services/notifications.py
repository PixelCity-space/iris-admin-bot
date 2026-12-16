import os
import random
from typing import Any

import aiohttp
import discord

from iris.config import Config, log
from iris.services.card_assets import get_welcome_card
from iris.utils import is_hex_color, parse_color, utc_now


class NotificationService:
    @staticmethod
    def _fmt(
        text: str,
        member: discord.Member,
        boost_count: int = 0,
        boost_tier: int = 0,
        member_count: int | None = None,
    ) -> str:
        if not text:
            return text

        guild = member.guild
        if member_count is None:
            member_count = sum(1 for m in guild.members if not m.bot)

        return (
            text.replace("{user.mention}", member.mention)
            .replace("{user.name}", member.name)
            .replace("{user.display_name}", member.display_name)
            .replace("{guild.name}", guild.name)
            .replace("{member_count}", str(member_count))
            .replace("{boost_count}", str(boost_count))
            .replace("{boost_tier}", str(boost_tier))
        )

    @staticmethod
    def _resolve_icon(value: str, member: discord.Member) -> str | None:
        if not value:
            return None
        if value == "{user.avatar}":
            return member.display_avatar.url if member.display_avatar else None
        if value == "{guild.icon}":
            return member.guild.icon.url if member.guild.icon else None
        return value

    @staticmethod
    def _allowed_mentions(member: discord.Member) -> discord.AllowedMentions:
        """Allow pinging only the target member while blocking @everyone/@here/role injection."""
        return discord.AllowedMentions(everyone=False, roles=False, users=[discord.Object(id=member.id)])

    @classmethod
    async def _send_fallback_greeting(
        cls,
        channel,
        config: dict,
        member: discord.Member,
        boost_count: int,
        boost_tier: int,
        member_count: int | None = None,
    ) -> None:
        try:
            await channel.send(
                content=cls._fallback_greeting(config, member, boost_count, boost_tier, member_count),
                allowed_mentions=cls._allowed_mentions(member),
            )
        except (discord.HTTPException, OSError) as fb_err:
            log.error(
                f"Failed to send fallback greeting for member={member.id} in guild={member.guild.id} "
                f"channel={getattr(channel, 'id', channel)}: {type(fb_err).__name__}: {fb_err}",
                exc_info=True,
            )

    @staticmethod
    def _fallback_greeting(
        config: dict,
        member: discord.Member,
        boost_count: int,
        boost_tier: int,
        member_count: int | None = None,
    ) -> str:
        text = NotificationService._fmt(config.get("greeting", ""), member, boost_count, boost_tier, member_count)
        return text or member.mention

    @classmethod
    async def send_notification(
        cls,
        member: discord.Member,
        config: dict,
        mode_override: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        if not config or not config.get("enabled", False):
            log.debug(f"Notification skipped for {member.id} in {member.guild.name} ({member.guild.id}): disabled in config.")
            return

        channel_id = config.get("channel_id")
        if not channel_id:
            log.warning(f"Notification enabled in {member.guild.name} ({member.guild.id}) but channel_id is not configured.")
            return

        channel = member.guild.get_channel(channel_id)
        if not channel:
            log.warning(f"Notification channel {channel_id} not found in {member.guild.name} ({member.guild.id}).")
            return

        mode = mode_override or config.get("mode", "image")
        boost_count = member.guild.premium_subscription_count or 0
        boost_tier = member.guild.premium_tier or 0
        member_count = sum(1 for m in member.guild.members if not m.bot)

        if mode == "image":
            await cls._send_image_card(
                channel, member, config, boost_count, boost_tier, member_count=member_count, session=session
            )
        elif mode == "embed":
            await cls._send_embed(channel, member, config, boost_count, boost_tier, member_count=member_count)
        else:
            raise ValueError(f"Unsupported notification mode: {mode!r} (expected 'image' or 'embed')")

    @classmethod
    async def _send_image_card(
        cls,
        channel,
        member: discord.Member,
        config: dict,
        boost_count: int,
        boost_tier: int = 0,
        member_count: int | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        try:
            greeting = cls._fmt(config.get("greeting", ""), member, boost_count, boost_tier, member_count)
            raw_images = config.get("images", [])
            if raw_images is None:
                raw_images = []
            if not isinstance(raw_images, list):
                raise TypeError(f"notification 'images' must be a list of strings, got {type(raw_images).__name__}")
            bg_urls = list(raw_images)

            main_text = cls._fmt(config.get("card_main_text", "{user.name}"), member, boost_count, boost_tier, member_count)
            sub_text = cls._fmt(config.get("card_sub_text", ""), member, boost_count, boost_tier, member_count)
            avatar_url = member.display_avatar.url if member.display_avatar else None

            image_buffer = await get_welcome_card(
                avatar_url=avatar_url,
                main_text=main_text,
                sub_text=sub_text,
                bg_urls=bg_urls,
                style_config=config,
                session=session,
            )

            file = discord.File(fp=image_buffer, filename="notification.png")
            await channel.send(
                content=greeting or None,
                file=file,
                allowed_mentions=cls._allowed_mentions(member),
            )
            log.info(
                f"Sent image notification for {member.display_name} ({member.id}) in guild={member.guild.id} "
                f"to #{getattr(channel, 'name', channel.id)} ({getattr(channel, 'id', channel)})."
            )
        except (aiohttp.ClientError, discord.HTTPException, OSError, TimeoutError) as e:
            log.error(
                f"Failed to send image card for member={member.id} in guild={member.guild.id} "
                f"channel={getattr(channel, 'id', channel)}: {type(e).__name__}: {e}",
                exc_info=True,
            )
            await cls._send_fallback_greeting(channel, config, member, boost_count, boost_tier, member_count)

    @classmethod
    async def _send_embed(
        cls,
        channel,
        member: discord.Member,
        config: dict,
        boost_count: int,
        boost_tier: int = 0,
        member_count: int | None = None,
    ) -> None:
        try:
            color = parse_color(config.get("color") or "0x3498DB", strict=False)
            description = cls._fmt(config.get("description", ""), member, boost_count, boost_tier, member_count)
            title = (
                cls._fmt(config.get("title", ""), member, boost_count, boost_tier, member_count)
                if config.get("title")
                else None
            )
            title_url = config.get("title_url", "") or None

            embed = discord.Embed(
                title=title,
                url=title_url,
                description=description or None,
                color=color,
            )

            if config.get("show_timestamp", False):
                embed.timestamp = utc_now()

            header_text = config.get("header_text", "")
            if header_text:
                header_text = cls._fmt(header_text, member, boost_count, boost_tier, member_count)
                header_icon = cls._resolve_icon(config.get("header_icon", ""), member)
                header_url = config.get("header_url", "") or None
                embed.set_author(name=header_text, icon_url=header_icon, url=header_url)

            thumb_url = cls._resolve_icon(config.get("thumbnail", ""), member)
            if thumb_url:
                embed.set_thumbnail(url=thumb_url)

            for field in config.get("fields", []):
                f_name = field.get("name", "")
                f_val = field.get("value", "")
                if f_name and f_val:
                    embed.add_field(
                        name=cls._fmt(f_name, member, boost_count, boost_tier, member_count),
                        value=cls._fmt(f_val, member, boost_count, boost_tier, member_count),
                        inline=field.get("inline", False),
                    )
                else:
                    log.warning(
                        f"Skipped notification embed field with empty name/value in {member.guild.name} ({member.guild.id})."
                    )

            images = config.get("images", [])
            if images is None:
                images = []
            if not isinstance(images, list):
                raise TypeError(f"notification 'images' must be a list of strings, got {type(images).__name__}")
            img_choice = str(random.choice(images)).strip() if images else ""

            attachment_file = None
            if img_choice and not is_hex_color(img_choice):
                if img_choice.startswith(("http://", "https://")):
                    embed.set_image(url=img_choice)
                else:
                    local_path = img_choice if os.path.isabs(img_choice) else os.path.join(Config.ROOT_DIR, img_choice)
                    if os.path.isfile(local_path):
                        fname = os.path.basename(local_path)
                        attachment_file = discord.File(local_path, filename=fname)
                        embed.set_image(url=f"attachment://{fname}")
                    else:
                        log.warning(
                            f"Notification embed image file not found: '{local_path}' "
                            f"(guild={member.guild.id}, channel={getattr(channel, 'id', channel)})"
                        )

            footer_text = config.get("footer_text", "")
            if footer_text:
                footer_text = cls._fmt(footer_text, member, boost_count, boost_tier, member_count)
                footer_icon = cls._resolve_icon(config.get("footer_icon", ""), member)
                embed.set_footer(text=footer_text, icon_url=footer_icon)

            greeting = cls._fmt(config.get("greeting", ""), member, boost_count, boost_tier, member_count)
            send_kwargs: dict[str, Any] = {
                "content": greeting or None,
                "embed": embed,
                "allowed_mentions": cls._allowed_mentions(member),
            }
            if attachment_file:
                send_kwargs["file"] = attachment_file
            await channel.send(**send_kwargs)
            log.info(
                f"Sent embed notification for {member.display_name} ({member.id}) in guild={member.guild.id} "
                f"to #{getattr(channel, 'name', channel.id)} ({getattr(channel, 'id', channel)})."
            )
        except (aiohttp.ClientError, discord.HTTPException, OSError, TimeoutError) as e:
            log.error(
                f"Failed to send notification embed for member={member.id} in guild={member.guild.id} "
                f"channel={getattr(channel, 'id', channel)}: {type(e).__name__}: {e}",
                exc_info=True,
            )
            await cls._send_fallback_greeting(channel, config, member, boost_count, boost_tier, member_count)
