from __future__ import annotations

from datetime import datetime, timezone


def as_utc(value: datetime | None) -> datetime | None:
    """Normalize a datetime to an aware UTC value.

    Datetimes reloaded from the database may be naive because the SQLAlchemy
    columns use ``DateTime`` without ``timezone=True``. Stored timestamps are
    UTC wall-clock, so a naive value is treated as UTC (not converted from a
    local zone) via ``replace``; an already-aware value is converted to UTC
    through ``astimezone``.

    Returns ``None`` when ``value`` is ``None``.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
