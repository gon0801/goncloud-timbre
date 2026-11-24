"""Provider stops: one classifier, three kinds, and the text each kind promises.

A turn can fail because a paid provider ran out of quota, which returns at an hour
the error prints, or because it ran out of balance, which returns only when
someone tops the account up. Both can arrive flagged `provider.quota`, so the kind
comes from the error text and from nowhere else.

The kind is what the notice may promise: an hour (quota), no hour (balance), or
that Timbre does not know (anything unrecognised).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import re

QUOTA_GRACE = timedelta(minutes=2)
QUOTA_TEXT_TZ = timezone(timedelta(hours=8))
QUOTA_TEXT_TZ_LABEL = "UTC+8"
NO_HOUR_LABEL = "sin hora"


class ProviderStopKind(str, Enum):
    """Why a project is held, as far as its notice may promise."""

    QUOTA_WITH_TIME = "quota_with_time"
    BALANCE = "balance"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ProviderStop:
    kind: ProviderStopKind
    resume_at: datetime | None = None
    provider: str | None = None


# Balance first: a balance error also carries `provider.quota` in its payload, and
# reading that label as quota is what promised David an hour that never comes.
_BALANCE_MARKERS: tuple[str, ...] = ("insufficient balance",)
_QUOTA_MARKERS: tuple[str, ...] = (
    "provider.quota",
    "usage limit reached",
    "usage limit",
)
_PROVIDER_NAMES: tuple[tuple[str, str], ...] = (
    ("opencode", "OpenCode"),
    ("deepseek", "DeepSeek"),
)
_RESET_RE = re.compile(
    r"reset at\s+(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})"
)

_PROBE_INTERVAL: dict[ProviderStopKind, timedelta] = {
    ProviderStopKind.QUOTA_WITH_TIME: timedelta(minutes=15),
    ProviderStopKind.BALANCE: timedelta(minutes=30),
    ProviderStopKind.UNKNOWN: timedelta(minutes=15),
}

_KIND_RANK: dict[ProviderStopKind, int] = {
    ProviderStopKind.UNKNOWN: 0,
    ProviderStopKind.QUOTA_WITH_TIME: 1,
    ProviderStopKind.BALANCE: 2,
}


def classify_provider_stop(
    error: str | None,
    *,
    failed_at: datetime | None = None,
) -> ProviderStop | None:
    """Return the provider stop a failed turn reported, or None for any other failure."""
    if not isinstance(error, str):
        return None
    lowered = error.lower()
    if any(marker in lowered for marker in _BALANCE_MARKERS):
        return ProviderStop(
            kind=ProviderStopKind.BALANCE,
            provider=_provider_name(lowered),
        )
    if not any(marker in lowered for marker in _QUOTA_MARKERS):
        return None
    resume_at = _parse_resume(error, failed_at=failed_at)
    if resume_at is None:
        return ProviderStop(
            kind=ProviderStopKind.UNKNOWN,
            provider=_provider_name(lowered),
        )
    return ProviderStop(
        kind=ProviderStopKind.QUOTA_WITH_TIME,
        resume_at=resume_at,
        provider=_provider_name(lowered),
    )


def is_quota_error(error: str | None) -> bool:
    """Return True when the failure is a provider stopping, whatever its kind."""
    return classify_provider_stop(error) is not None


def _parse_resume(error: str, *, failed_at: datetime | None) -> datetime | None:
    """Read the printed reset hour as UTC plus the grace, or None.

    The provider prints a naive wall clock. Measured on 2026-11-18 and 2026-11-23,
    the text is UTC+8: the "5 hour" window ending at 21:56:24 text time would start
    before the failure at 09:29:23Z only with an offset of at least +7h27, and a
    successful turn at 14:46:32Z disproves reading the 20:26:24 text as UTC.
    """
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


def parse_quota_resume(error: str | None, *, failed_at: datetime | None) -> datetime | None:
    """Return the instant a quota error says it returns, or None."""
    if not isinstance(error, str):
        return None
    return _parse_resume(error, failed_at=failed_at)


def _provider_name(lowered_error: str) -> str | None:
    for marker, name in _PROVIDER_NAMES:
        if marker in lowered_error:
            return name
    return None


def probe_interval(kind: ProviderStopKind) -> timedelta:
    """How long Timbre waits between touches to the coordinator for this kind."""
    return _PROBE_INTERVAL[kind]


def supersedes(new: ProviderStopKind, held: ProviderStopKind) -> bool:
    """True when `new` says more than `held` about what would unblock the project.

    Unknown knows nothing, a quota hour knows when it returns, and a balance knows
    that only a top-up ends it. A later failure that knows less (a retry with no
    hour, a generic error) leaves the wait alone, cadence included.
    """
    return _KIND_RANK[new] > _KIND_RANK[held]


def entry_next_check(kind: ProviderStopKind, since: datetime, now: datetime) -> datetime:
    """The first touch after a stop that starts at `since` and is first seen at `now`."""
    return max(since + probe_interval(kind), now)


def next_check_after_probe(
    kind: ProviderStopKind,
    now: datetime,
    resume_at: datetime | None,
) -> datetime:
    """The next touch once one has gone out: the hour, or one interval from now."""
    if kind is ProviderStopKind.QUOTA_WITH_TIME and resume_at is not None and resume_at > now:
        return resume_at
    return now + probe_interval(kind)


def entry_text(
    *,
    kind: ProviderStopKind,
    project_id: str,
    machine_name: str,
    provider: str | None,
    default_provider: str | None = None,
    resume_at: datetime | None,
    now: datetime,
) -> str:
    """The one notice David gets when a project enters a provider wait.

    `provider` is the account the error text named, which is certain. A session can
    be spawned with a model of its own, so the project default is context, never a
    claim about which account is empty: sending David to top up the wrong one costs
    a top-up and leaves the project stopped.
    """
    if (
        kind is ProviderStopKind.QUOTA_WITH_TIME
        and resume_at is not None
        and resume_at > now
    ):
        hour = format_vancouver_hhmm(resume_at)
        return (
            f"Se acabó la cuota en {project_id} (Timbre en {machine_name}).\n"
            f"Retomo solo a las {hour} Vancouver. No necesitas hacer nada."
        )
    if kind is ProviderStopKind.BALANCE:
        if provider is not None:
            return (
                f"Se acabó el saldo en {provider} para {project_id} "
                f"(Timbre en {machine_name}).\n"
                "Recarga saldo; retomo solo cuando haya. No necesitas hacer nada más."
            )
        hint = (
            f"Proveedor por defecto del proyecto: {default_provider}. "
            if default_provider is not None
            else ""
        )
        return (
            f"Se acabó el saldo en {project_id} (Timbre en {machine_name}).\n"
            f"{hint}Recarga saldo; retomo solo cuando haya. No necesitas hacer nada más."
        )
    return (
        f"Se paró el proveedor en {project_id} (Timbre en {machine_name}).\n"
        "No sé cuándo vuelve; pruebo cada 15 min. No necesitas hacer nada."
    )


def probe_summary(kind: ProviderStopKind, provider: str | None) -> str:
    """What the coordinator is told on each touch while the project is held."""
    who = provider or "el proveedor"
    if kind is ProviderStopKind.QUOTA_WITH_TIME:
        return (
            "volvió la cuota. Revisa los trabajadores con turno fallido y "
            "reanúdalos con ao send; luego sigue el plan."
        )
    if kind is ProviderStopKind.BALANCE:
        return (
            f"puede que ya haya saldo en {who}. Revisa los trabajadores con turno "
            "fallido y reanúdalos con ao send, sin cambiar de modelo; luego sigue el plan."
        )
    return (
        "prueba si el proveedor ya responde. Revisa los trabajadores con turno "
        "fallido y reanúdalos con ao send, sin cambiar de modelo; luego sigue el plan."
    )


def format_vancouver_hhmm(instant: datetime) -> str:
    """Format an instant as HH:MM in Vancouver (America/Vancouver, UTC-7 on 2026-11-23)."""
    try:
        from zoneinfo import ZoneInfo

        local = instant.astimezone(ZoneInfo("America/Vancouver"))
    except Exception:
        local = instant.astimezone(timezone(timedelta(hours=-7)))
    return local.strftime("%H:%M")
