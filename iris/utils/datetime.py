"""UTC date and timestamp normalization helpers."""

import datetime


def utc_now() -> datetime.datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.datetime.now(datetime.timezone.utc)


def utc_today() -> datetime.date:
    """Return the current UTC date."""
    return utc_now().date()


def to_naive_utc(value: datetime.datetime | None) -> datetime.datetime | None:
    """Normalize aware datetimes to naive UTC for PostgreSQL TIMESTAMP columns."""
    if value is None or not isinstance(value, datetime.datetime):
        return value
    if value.tzinfo is None:
        return value
    return value.astimezone(datetime.timezone.utc).replace(tzinfo=None)


def ensure_utc(value: datetime.datetime | None) -> datetime.datetime | None:
    """Ensure a datetime object is timezone-aware in UTC."""
    if value is None or not isinstance(value, datetime.datetime):
        return value
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc)

