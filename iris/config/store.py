"""JSON configuration file I/O and persistence helpers for bot and elite role IDs."""

import json
import os
from typing import Any

from iris.config.logging import log


def require_type(value: Any, expected_type: type | tuple[type, ...], context: str) -> Any:
    """Validate that a loaded JSON value has the expected Python type (excluding bool for numeric types)."""
    types = expected_type if isinstance(expected_type, tuple) else (expected_type,)
    is_numeric_only = any(t in (int, float) for t in types) and bool not in types
    if (is_numeric_only and isinstance(value, bool)) or not isinstance(value, expected_type):
        expected_names = " | ".join(t.__name__ for t in types)
        raise TypeError(
            f"Expected {expected_names} for {context}, got {type(value).__name__}"
        )
    return value


def require_key(mapping: dict[str, Any], key: str, expected_type: type | tuple[type, ...], context: str) -> Any:
    """Require key presence in a JSON mapping and enforce its expected Python type."""
    if key not in mapping:
        raise KeyError(f"Missing required key {key!r} in {context}")
    return require_type(mapping[key], expected_type, f"{context}.{key}")


def read_config_json(config_dir: str, filename: str) -> Any:
    """Read and parse a required JSON file from config_dir, logging helpful hints if missing."""
    path = os.path.join(config_dir, filename)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        stem = filename[:-5] if filename.endswith(".json") else filename
        example_path = os.path.join(config_dir, f"{stem}.example.json")
        if os.path.exists(example_path):
            log.error(
                f"Missing required config {path}. "
                f"Copy {example_path} to {path} or run 'python main.py --init'."
            )
        else:
            log.error(f"Missing required config {path}.")
        raise
    except Exception as e:
        log.error(f"Error loading required config {path}: {e}", exc_info=True)
        raise


def write_config_json(config_dir: str, filename: str, data: Any) -> None:
    """Atomically format and write a JSON config file inside config_dir."""
    path = os.path.join(config_dir, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
        f.write("\n")


def persist_elite_role_ids(cfg: Any, updates: dict[str, int]) -> bool:
    """Persist newly created elite role IDs into elites.json and refresh cfg.ELITE_ROLES."""
    if not updates:
        return True
    elites = require_type(read_config_json(cfg.CONFIG_DIR, "elites.json"), dict, "config/elites.json")
    for key, role_id in updates.items():
        if key not in elites or not isinstance(elites[key], dict):
            raise KeyError(f"Unknown or invalid elite category key {key!r} in config/elites.json")
        if isinstance(role_id, bool) or not isinstance(role_id, int) or role_id < 0:
            raise ValueError(f"Invalid role_id {role_id!r} for elite category {key!r}")
        elites[key]["role_id"] = role_id
    try:
        write_config_json(cfg.CONFIG_DIR, "elites.json", elites)
        cfg.ELITE_ROLES = elites
        return True
    except OSError as e:
        log.error(f"Error updating elite role IDs in elites.json: {e}", exc_info=True)
        return False


def persist_bot_role_ids(cfg: Any, updates: dict[str, int]) -> bool:
    """Persist newly created system role IDs into bot.json and refresh matching attributes on cfg."""
    if not updates:
        return True
    field_map = {
        "stage_1": ("stage_1_id", "STAGE_1_ROLE_ID"),
        "stage_2": ("stage_2_id", "STAGE_2_ROLE_ID"),
        "basic_member": ("basic_member_role_id", "BASIC_MEMBER_ROLE_ID"),
    }
    for key, role_id in updates.items():
        if key not in field_map:
            raise KeyError(f"Unknown system role key {key!r} for config/bot.json")
        if isinstance(role_id, bool) or not isinstance(role_id, int) or role_id < 0:
            raise ValueError(f"Invalid role_id {role_id!r} for system role {key!r}")

    bot_data = require_type(read_config_json(cfg.CONFIG_DIR, "bot.json"), dict, "config/bot.json")
    roles = require_type(bot_data.get("roles"), dict, "config/bot.json:roles")
    pending_attrs: list[tuple[str, int]] = []
    for key, role_id in updates.items():
        json_key, attr_name = field_map[key]
        roles[json_key] = role_id
        pending_attrs.append((attr_name, role_id))
    try:
        write_config_json(cfg.CONFIG_DIR, "bot.json", bot_data)
        for attr_name, role_id in pending_attrs:
            setattr(cfg, attr_name, role_id)
        return True
    except OSError as e:
        log.error(f"Error updating system role IDs in bot.json: {e}", exc_info=True)
        return False

