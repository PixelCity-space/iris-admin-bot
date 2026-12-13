"""Logging configuration writing to logs/activity_bot.log and stdout."""

import logging
from logging.handlers import RotatingFileHandler
import os
import sys

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_LOGS_DIR = os.path.join(_ROOT_DIR, "logs")


def setup_logger(name: str = "ActivityBot", log_file: str | None = None, level: int = logging.INFO) -> logging.Logger:
    """Create and configure a rotating file + console logger."""
    os.makedirs(_LOGS_DIR, exist_ok=True)
    target_file = log_file or os.path.join(_LOGS_DIR, "activity_bot.log")

    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    handler = RotatingFileHandler(target_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    logger = logging.getLogger(name)
    logger.setLevel(level)
    if not logger.handlers:
        logger.addHandler(handler)
        logger.addHandler(console_handler)

    return logger


log = setup_logger()


def log_unhandled_exception(exc_type, exc_value, exc_traceback) -> None:
    """Global exception hook ensuring unhandled crashes are captured in logs."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    log.critical("Unhandled critical error:", exc_info=(exc_type, exc_value, exc_traceback))


sys.excepthook = log_unhandled_exception

