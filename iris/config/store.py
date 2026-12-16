"""JSON configuration file I/O and persistence helpers for bot and elite role IDs."""

import json
import os
from typing import Any

from iris.config.logging import log


def require_type(value: Any, expected_type: type, context: str) -> Any:
    """Validate that a loaded JSON value has the expected Python type."""
    if not isinstance(value, expected_type):
        raise TypeError(
            f"Expected {expected_type.__name__} for {context}, got {type(value).__name__}"
        )
    return value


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
    try:
        elites = require_type(read_config_json(cfg.CONFIG_DIR, "elites.json"), dict, "config/elites.json")
        for key, role_id in updates.items():
            if key in elites and isinstance(elites[key], dict):
                elites[key]["role_id"] = role_id
            else:
                log.warning(f"Skipping elite role_id update for unknown/invalid key '{key}' in elites.json.")
        write_config_json(cfg.CONFIG_DIR, "elites.json", elites)
        cfg.ELITE_ROLES = elites
        return True
    except Exception as e:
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
    try:
        bot_data = require_type(read_config_json(cfg.CONFIG_DIR, "bot.json"), dict, "config/bot.json")
        roles = require_type(bot_data.setdefault("roles", {}), dict, "config/bot.json:roles")
        pending_attrs: list[tuple[str, int]] = []
        for key, role_id in updates.items():
            if key in field_map:
                json_key, attr_name = field_map[key]
                roles[json_key] = role_id
                pending_attrs.append((attr_name, role_id))
            else:
                log.warning(f"Skipping system role_id update for unknown key '{key}' in bot.json.")
        write_config_json(cfg.CONFIG_DIR, "bot.json", bot_data)
        for attr_name, role_id in pending_attrs:
            setattr(cfg, attr_name, role_id)
        return True
    except Exception as e:
        log.error(f"Error updating system role IDs in bot.json: {e}", exc_info=True)
        return False

