"""Logging configuration writing to logs/activity_bot.log and stdout."""

import logging
import os
import sys
from logging.handlers import RotatingFileHandler

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_LOGS_DIR = os.path.join(_ROOT_DIR, "logs")


def parse_log_level(level_name: str | None, default: int = logging.INFO) -> tuple[int, bool]:
    """Parse a logging level name (e.g. 'DEBUG', 'INFO') returning (level_int, is_valid)."""
    if not level_name:
        return default, True
    normalized = level_name.strip().upper()
    mapping = {
        "CRITICAL": logging.CRITICAL,
        "ERROR": logging.ERROR,
        "WARNING": logging.WARNING,
        "WARN": logging.WARNING,
        "INFO": logging.INFO,
        "DEBUG": logging.DEBUG,
    }
    if normalized in mapping:
        return mapping[normalized], True
    return default, False


def setup_logger(name: str = "ActivityBot", log_file: str | None = None, level: int | None = None) -> logging.Logger:
    """Create and configure a rotating file + console logger."""
    os.makedirs(_LOGS_DIR, exist_ok=True)
    target_file = log_file or os.path.join(_LOGS_DIR, "activity_bot.log")
    if level is None:
        raw_level = os.getenv("LOG_LEVEL")
        resolved_level, is_valid = parse_log_level(raw_level, logging.INFO)
        if not is_valid:
            raise ValueError(f"Invalid LOG_LEVEL {raw_level!r}")
    else:
        resolved_level = level

    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    handler = RotatingFileHandler(target_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    logger = logging.getLogger(name)
    logger.setLevel(resolved_level)
    if not logger.handlers:
        logger.addHandler(handler)
        logger.addHandler(console_handler)

    if name == "ActivityBot":
        discord_logger = logging.getLogger("discord")
        discord_logger.setLevel(logging.WARNING)
        if not discord_logger.handlers:
            discord_logger.addHandler(handler)
            discord_logger.addHandler(console_handler)

    return logger


log = setup_logger()


def configure_log_level(level_name: str | None) -> int:
    """Update the shared ActivityBot logger level from environment/config."""
    resolved, is_valid = parse_log_level(level_name, logging.INFO)
    if not is_valid:
        raise ValueError(f"Invalid LOG_LEVEL {level_name!r}")
    log.setLevel(resolved)
    return resolved


def log_unhandled_exception(exc_type, exc_value, exc_traceback) -> None:
    """Global exception hook ensuring unhandled crashes are captured in logs."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    log.critical("Unhandled critical error:", exc_info=(exc_type, exc_value, exc_traceback))


sys.excepthook = log_unhandled_exception

