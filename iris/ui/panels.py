"""Persistent interactive panel builders and Discord component-tree diff helpers."""

from typing import Any

import discord
from discord.ui import ActionRow, Container, LayoutView, MediaGallery, Section, Separator, TextDisplay, Thumbnail

from iris.config import Messages, log
from iris.utils import parse_color

BUTTON_STYLE_MAP = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
    "blurple": discord.ButtonStyle.primary,
    "grey": discord.ButtonStyle.secondary,
    "gray": discord.ButtonStyle.secondary,
    "green": discord.ButtonStyle.success,
    "red": discord.ButtonStyle.danger,
}


class ReactionRoleButton(discord.ui.Button):
    """Persistent button bound to a guild role ID."""

    def __init__(
        self,
        role_id: int,
        label: str | None = None,
        emoji: str | None = None,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    ):
        super().__init__(style=style, label=label, emoji=emoji, custom_id=f"rr_btn:{role_id}")


def _normalize_value(val: Any) -> Any:
    to_dict = getattr(val, "to_dict", None)
    if callable(to_dict):
        raw = to_dict()
        if isinstance(raw, dict):
            return _normalize_component_dict(raw)
        return raw
    if isinstance(val, dict):
        return _normalize_component_dict(val)
    return val


def _normalize_component_dict(data: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for k, v in data.items():
        if k == "id":
            continue
        if isinstance(v, list):
            normalized[k] = [_normalize_value(item) for item in v]
        else:
            normalized[k] = _normalize_value(v)
    return normalized


def normalize_component_tree(items) -> list[dict]:
    """Normalize a serialized component tree by stripping server-assigned IDs for equality checks."""
    out: list[dict] = []
    for item in items or ():
        to_dict = getattr(item, "to_dict", None)
        raw = to_dict() if callable(to_dict) else dict(item)
        if not isinstance(raw, dict):
            raise TypeError(f"Expected dict from component serialization, got {type(raw).__name__}")
        out.append(_normalize_component_dict(raw))
    return out


def _new_action_row() -> ActionRow[Any]:
    return ActionRow()


_MAX_BUTTONS_PER_ROW = 5
_MAX_ACTION_ROWS = 5
_MAX_BUTTONS_PER_PANEL = _MAX_BUTTONS_PER_ROW * _MAX_ACTION_ROWS


def build_reaction_role_panel_view(
    config_data: dict,
    mappings: list[dict],
    bot_name: str,
) -> LayoutView:
    """Build the LayoutView for a reaction-role or button-role panel."""
    view = LayoutView()
    container: Container[Any] = Container(
        accent_color=discord.Color(parse_color(config_data.get("color") or "0x5865F2"))
    )

    title = (config_data.get("title") or Messages.RR_DEFAULT_TITLE).replace("{bot_name}", bot_name)
    desc = (config_data.get("description") or Messages.RR_DEFAULT_DESC).replace("{bot_name}", bot_name)
    content_text = f"## {title}\n{desc}"

    thumbnail_url = config_data.get("thumbnail")
    if thumbnail_url:
        container.add_item(Section(content_text, accessory=Thumbnail(thumbnail_url)))
    else:
        container.add_item(TextDisplay(content_text))

    mode = config_data.get("mode")
    if mode not in ("reactions", "buttons"):
        raise ValueError(f"Unsupported reaction role panel mode: {mode!r} (expected 'reactions' or 'buttons')")
    show_list = config_data.get("show_list", True)
    list_quote = config_data.get("list_quote", True)
    list_prefix = config_data.get("list_prefix", "▪️")
    prefix_fmt = f"{list_prefix} " if list_prefix else ""

    if mode == "reactions":
        if show_list and mappings:
            container.add_item(Separator(visible=False))
            lines = []
            for m_idx, m in enumerate(mappings):
                if not m.get("emoji"):
                    log.warning(
                        f"Reaction role panel '{config_data.get('identifier', '<unknown>')}' mapping[{m_idx}] "
                        f"skipped in 'reactions' mode: missing 'emoji'."
                    )
                    continue
                lines.append(f"{prefix_fmt}{m['emoji']} **{m.get('label', '')}**")
            if lines:
                quote_prefix = ">>> " if list_quote else ""
                container.add_item(TextDisplay(quote_prefix + "\n".join(lines)))
    else:
        row_size = min(max(int(config_data.get("row_size", _MAX_BUTTONS_PER_ROW)), 1), _MAX_BUTTONS_PER_ROW)
        rows: list[ActionRow[Any]] = []
        current_row = _new_action_row()
        button_count = 0
        for m_idx, mapping in enumerate(mappings):
            role_id = mapping.get("role_id")
            if not role_id:
                log.warning(
                    f"Button panel '{config_data.get('identifier', '<unknown>')}' mapping[{m_idx}] "
                    f"(role_name={mapping.get('role_name')!r}, label={mapping.get('label')!r}) "
                    f"skipped: missing resolved 'role_id'."
                )
                continue
            if len(current_row.children) >= row_size:
                rows.append(current_row)
                current_row = _new_action_row()
            button_count += 1
            if len(rows) >= _MAX_ACTION_ROWS or button_count > _MAX_BUTTONS_PER_PANEL:
                raise ValueError(
                    f"Button panel {config_data.get('identifier')!r} exceeds Discord's limit of "
                    f"{_MAX_ACTION_ROWS} action rows / {_MAX_BUTTONS_PER_PANEL} buttons"
                )
            raw_style = mapping.get("style")
            style_str = (raw_style if raw_style is not None else "secondary").lower()
            if style_str not in BUTTON_STYLE_MAP:
                raise ValueError(
                    f"Unsupported button style {style_str!r} for role {role_id} in panel {config_data.get('identifier')!r}"
                )
            style = BUTTON_STYLE_MAP[style_str]
            current_row.add_item(
                ReactionRoleButton(
                    role_id=role_id,
                    label=mapping.get("label"),
                    emoji=mapping.get("emoji"),
                    style=style,
                )
            )
        if len(current_row.children) > 0:
            rows.append(current_row)
        for row in rows:
            container.add_item(row)

    image = config_data.get("image")
    if image:
        container.add_item(Separator(visible=False))
        container.add_item(MediaGallery(discord.MediaGalleryItem(image)))
    view.add_item(container)
    return view

