"""Quota exhaustion helpers: detect the provider error, read its reset time, format local time."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

QUOTA_GRACE = timedelta(minutes=2)
QUOTA_RETRY_NO_TIME = timedelta(minutes=15)
QUOTA_TEXT_TZ = timezone(timedelta(hours=8))
QUOTA_TEXT_TZ_LABEL = "UTC+8"

_QUOTA_MARKERS: tuple[str, ...] = (
    "provider.quota",
    "usage limit reached",
    "usage limit",
)
_RESET_RE = re.compile(
    r"reset at\s+(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})"
)


def is_quota_error(error: str | None) -> bool:
    """Return True when a failed turn's error text reports an exhausted provider quota."""
    if not isinstance(error, str):
        return False
    lowered = error.lower()
    return any(marker in lowered for marker in _QUOTA_MARKERS)


def parse_quota_resume(error: str | None, *, failed_at: datetime | None) -> datetime | None:
    """Return the UTC instant when the quota returns, plus the 2 minute grace, or None.

    The provider prints a naive wall clock. Measured on 2026-11-18 and 2026-11-23, the
    text is UTC+8: the "5 hour" window ending at 21:56:24 text time would start before
    the failure at 09:29:23Z only with an offset of at least +7h27, and a successful
    turn at 14:46:32Z disproves reading the 20:26:24 text as UTC.
    """
    if not isinstance(error, str):
        return None
    match = _RESET_RE.search(error)
    if match is None:
        return None
    try:
        naive = datetime(*(int(part) for part in match.groups()))
    except ValueError:
        return None
    resume = naive.replace(tzinfo=QUOTA_TEXT_TZ).astimezone(timezone.utc) + QUOTA_GRACE
    if failed_at is not None and resume < failed_at:
        return None
    return resume


def format_vancouver_hhmm(instant: datetime) -> str:
    """Format an instant as HH:MM in Vancouver (America/Vancouver, UTC-7 on 2026-11-23)."""
    try:
        from zoneinfo import ZoneInfo

        local = instant.astimezone(ZoneInfo("America/Vancouver"))
    except Exception:
        local = instant.astimezone(timezone(timedelta(hours=-7)))
    return local.strftime("%H:%M")
