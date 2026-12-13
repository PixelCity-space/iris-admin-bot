"""Unit tests for iris.utils helpers."""

import datetime

import discord

from iris.utils import ensure_utc, parse_color, text_to_discord_file, to_naive_utc


def test_datetime_normalization():
    aware = datetime.datetime(2026, 5, 1, 12, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))
    naive = to_naive_utc(aware)
    assert naive.tzinfo is None
    assert naive.hour == 10
    assert ensure_utc(naive).tzinfo == datetime.timezone.utc


def test_color_parsing_and_discord_file():
    assert parse_color("#ff00aa") == 0xFF00AA
    assert parse_color("0x123456") == 0x123456
    assert parse_color("invalid", default=0xABCDEF) == 0xABCDEF

    f = text_to_discord_file("hello", "test.txt")
    assert isinstance(f, discord.File)
    assert f.filename == "test.txt"

