"""Unit tests for iris.config.i18n and locale symmetry."""

import json
import pathlib

from iris.config import Config, Messages


def test_locales_are_symmetric_and_loaded():
    locales_dir = pathlib.Path(Config.LOCALES_DIR)
    hu = json.loads((locales_dir / "hu.json").read_text(encoding="utf-8"))
    en = json.loads((locales_dir / "en.json").read_text(encoding="utf-8"))
    assert set(hu.keys()) == set(en.keys())

    Messages.load_language("en")
    assert "Top 10" in Messages.LB_TITLE_ALLTIME
    Messages.load_language(Config.LANGUAGE)

