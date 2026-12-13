"""UTC date and timestamp normalization helpers."""

import datetime
from typing import overload


def utc_now() -> datetime.datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.datetime.now(datetime.UTC)


def utc_today() -> datetime.date:
    """Return the current UTC date."""
    return utc_now().date()


@overload
def to_naive_utc(value: datetime.datetime) -> datetime.datetime: ...


@overload
def to_naive_utc(value: None) -> None: ...


def to_naive_utc(value: datetime.datetime | None) -> datetime.datetime | None:
    """Normalize aware datetimes to naive UTC for PostgreSQL TIMESTAMP columns."""
    if value is None:
        return None
    if not isinstance(value, datetime.datetime):
        raise TypeError(f"Expected datetime.datetime or None, got {type(value).__name__}")
    if value.tzinfo is None:
        return value
    return value.astimezone(datetime.UTC).replace(tzinfo=None)


@overload
def ensure_utc(value: datetime.datetime) -> datetime.datetime: ...


@overload
def ensure_utc(value: None) -> None: ...


def ensure_utc(value: datetime.datetime | None) -> datetime.datetime | None:
    """Ensure a datetime object is timezone-aware in UTC."""
    if value is None:
        return None
    if not isinstance(value, datetime.datetime):
        raise TypeError(f"Expected datetime.datetime or None, got {type(value).__name__}")
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.UTC)
    return value.astimezone(datetime.UTC)

