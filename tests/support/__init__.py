"""Shared test support: the one double for AO, gh, ao.db and Telegram."""

from __future__ import annotations

from datetime import datetime, timezone


def _utc(
    year: int | str,
    month: int = 1,
    day: int = 1,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
) -> datetime:
    """The one UTC builder every test shares: components, or one ISO string."""
    if isinstance(year, str):
        return datetime.fromisoformat(year.replace("Z", "+00:00"))
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
