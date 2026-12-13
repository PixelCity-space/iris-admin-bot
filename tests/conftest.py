"""Root pytest configuration bootstrapping example configs on fresh clones/CI."""

import os
import shutil
import tempfile
from pathlib import Path

_TEMP_CONFIG_DIR: str | None = None


def pytest_configure(config) -> None:
    """Populate IRIS_CONFIG_DIR from config/*.example.json if local JSON configs are absent."""
    global _TEMP_CONFIG_DIR
    root = Path(__file__).resolve().parent.parent
    cfg_dir = root / "config"
    if not os.getenv("IRIS_CONFIG_DIR") and not (cfg_dir / "bot.json").is_file():
        tmp_dir = tempfile.mkdtemp(prefix="iris_test_cfg_")
        for src in cfg_dir.glob("*.example.json"):
            dst = Path(tmp_dir) / (src.name.removesuffix(".example.json") + ".json")
            shutil.copyfile(src, dst)
        os.environ["IRIS_CONFIG_DIR"] = tmp_dir
        _TEMP_CONFIG_DIR = tmp_dir


def pytest_unconfigure(config) -> None:
    global _TEMP_CONFIG_DIR
    if _TEMP_CONFIG_DIR and Path(_TEMP_CONFIG_DIR).exists():
        shutil.rmtree(_TEMP_CONFIG_DIR, ignore_errors=True)
        _TEMP_CONFIG_DIR = None

