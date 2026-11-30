"""Provider stops: one classifier, the quota state machine, and the text it promises.

A turn can fail because a paid provider ran out of quota, which returns at an hour
the error prints, or because it ran out of balance, which returns only when
someone tops the account up. Both can arrive flagged `provider.quota`, so the kind
comes from the error text and from nowhere else.

The kind is what the notice may promise: an hour (quota), no hour (balance), or
that Timbre does not know (anything unrecognised).

`step` and `after_probes` are the whole machine and they are pure: they read a
`QuotaBook` and a `Foto`, never mutate either, never send and never read AO. A
balance with no provider name in its error text asks the injected
`default_provider` for the project's model, which is the one read the caller
performs; everything else the dispatcher needs is returned as notices and events.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
import re
from typing import Any

from timbre import keys as timbre_keys
from timbre.models import (
    Foto,
    Hecho,
    SessionSnapshot,
    TurnSnapshot,
    find_live_orchestrator,
    format_utc_timestamp,
    parse_utc_timestamp,
)

QUOTA_GRACE = timedelta(minutes=2)
QUOTA_TEXT_TZ = timezone(timedelta(hours=8))
QUOTA_TEXT_TZ_LABEL = "UTC+8"
NO_HOUR_LABEL = "sin hora"

# A failure of a project with no saved wait older than this is stale: it cannot be
# the stop we are waiting for, so it opens nothing.
QUOTA_ENTRY_WINDOW = timedelta(hours=6)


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


# -- the persisted piece ------------------------------------------------------------


@dataclass
class QuotaWait:
    """A project held while one of its providers is stopped, whatever the kind.

    The source turn anchors probe keys. The kind decides what the notice may
    promise and how often the coordinator is touched; the hour, when there is one,
    can come from a later failure than the source turn.
    """

    since: datetime
    source_session_id: str
    source_turn_id: str
    resume_at: datetime | None
    next_check: datetime
    seen_turn_ids: list[str] = field(default_factory=list)
    probe_seq: int = 0
    resume_source: tuple[datetime, str] | None = None
    notice_pending: bool = False
    kind: ProviderStopKind = ProviderStopKind.UNKNOWN
    provider: str | None = None
    default_provider: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "since": format_utc_timestamp(self.since),
            "source_session_id": self.source_session_id,
            "source_turn_id": self.source_turn_id,
            "resume_at": (
                format_utc_timestamp(self.resume_at) if self.resume_at is not None else None
            ),
            "next_check": format_utc_timestamp(self.next_check),
            "seen_turn_ids": list(self.seen_turn_ids),
            "probe_seq": self.probe_seq,
            "resume_source": (
                [format_utc_timestamp(self.resume_source[0]), self.resume_source[1]]
                if self.resume_source is not None else None
            ),
            "notice_pending": self.notice_pending,
            "kind": self.kind.value,
            "provider": self.provider,
            "default_provider": self.default_provider,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QuotaWait | None:
        try:
            since = parse_utc_timestamp(str(data["since"]))
            next_check = parse_utc_timestamp(str(data["next_check"]))
        except (KeyError, ValueError):
            return None
        resume_raw = data.get("resume_at")
        resume_at: datetime | None = None
        if isinstance(resume_raw, str):
            try:
                resume_at = parse_utc_timestamp(resume_raw)
            except ValueError:
                resume_at = None
        source_turn_id = str(data.get("source_turn_id", ""))
        seen_raw = data.get("seen_turn_ids")
        seen_turn_ids = (
            [i for i in seen_raw if isinstance(i, str)]
            if isinstance(seen_raw, list)
            else []
        )
        if not seen_turn_ids and source_turn_id:
            seen_turn_ids = [source_turn_id]
        resume_source = None
        source_raw = data.get("resume_source")
        if (
            isinstance(source_raw, list)
            and len(source_raw) == 2
            and all(isinstance(part, str) for part in source_raw)
        ):
            try:
                resume_source = (parse_utc_timestamp(source_raw[0]), source_raw[1])
            except ValueError:
                pass
        probe_raw = data.get("probe_seq", 0)
        probe_seq = probe_raw if isinstance(probe_raw, int) and probe_raw >= 0 else 0
        # A wait saved before kinds existed carried only the hour: an hour means
        # quota with a time, no hour means Timbre never knew when it returns.
        kind = _stop_kind(data.get("kind"), resume_at)
        provider_raw = data.get("provider")
        default_raw = data.get("default_provider")
        return cls(
            since=since,
            source_session_id=str(data.get("source_session_id", "")),
            source_turn_id=source_turn_id,
            resume_at=resume_at,
            next_check=next_check,
            seen_turn_ids=seen_turn_ids,
            probe_seq=probe_seq,
            resume_source=resume_source,
            notice_pending=data.get("notice_pending") is True,
            kind=kind,
            provider=provider_raw if isinstance(provider_raw, str) else None,
            default_provider=(
                default_raw if isinstance(default_raw, str) else None
            ),
        )


def _stop_kind(raw: Any, resume_at: datetime | None) -> ProviderStopKind:
    try:
        return ProviderStopKind(raw)
    except ValueError:
        return (
            ProviderStopKind.QUOTA_WITH_TIME
            if resume_at is not None
            else ProviderStopKind.UNKNOWN
        )


@dataclass
class QuotaBook:
    """Provider waits and the failures already answered (before `quota_wait`, `ignored_failed_turns`).

    `answered` keeps the order the state file had: the v1 -> v2 -> v1 round trip must
    give back the same list, so it is a tuple and not a set, and `answered_for` is the
    set view the machine needs.
    """

    waits: dict[str, QuotaWait] = field(default_factory=dict)
    answered: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.waits = dict(self.waits)
        self.answered = {
            pid: tuple(dict.fromkeys(ids)) for pid, ids in self.answered.items()
        }

    def __len__(self) -> int:
        return len(self.waits)

    def __contains__(self, project_id: object) -> bool:
        return project_id in self.waits

    def is_empty(self) -> bool:
        return not self.waits

    def items(self) -> tuple[tuple[str, QuotaWait], ...]:
        return tuple(self.waits.items())

    def projects(self) -> tuple[str, ...]:
        return tuple(self.waits)

    def get(self, project_id: str) -> QuotaWait | None:
        return self.waits.get(project_id)

    def put(self, project_id: str, wait: QuotaWait) -> None:
        self.waits[project_id] = wait

    def remove(self, project_id: str) -> None:
        self.waits.pop(project_id, None)

    def answered_for(self, project_id: str) -> frozenset[str]:
        return frozenset(self.answered.get(project_id, ()))

    def set_answered(self, project_id: str, turn_ids: Iterable[str]) -> None:
        self.answered[project_id] = tuple(dict.fromkeys(turn_ids))

    def to_waits(self) -> dict[str, Any]:
        return {pid: wait.to_dict() for pid, wait in self.waits.items()}

    def to_answered(self) -> dict[str, list[str]]:
        return {pid: list(ids) for pid, ids in self.answered.items()}


# -- what the machine returns -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Event:
    """One telemetry line the machine decided; the caller writes it.

    `fields` keeps the order the event has always had in `events.jsonl`: the
    dispatcher only adds the shared `ts` and `event` keys in front.
    """

    name: str
    fields: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self, ts: datetime | str) -> dict[str, Any]:
        stamp = ts if isinstance(ts, str) else format_utc_timestamp(ts)
        return {"ts": stamp, "event": self.name, **self.fields}


@dataclass(frozen=True, slots=True)
class EntryNotice:
    """The one Telegram David gets when a project enters a provider wait."""

    project_id: str
    fact_key: str
    text: str


@dataclass(frozen=True, slots=True)
class QuotaStep:
    """What one tick decided about the waits: the new book and what to send."""

    book: QuotaBook
    blocked: frozenset[str]
    probes: tuple[Hecho, ...]
    notices: tuple[EntryNotice, ...]
    events: tuple[Event, ...]


ProviderLookup = Callable[[str, str], str | None]


# -- the machine --------------------------------------------------------------------


def step(
    book: QuotaBook,
    foto: Foto,
    *,
    projects: frozenset[str],
    now: datetime,
    machine: str,
    default_provider: ProviderLookup,
) -> QuotaStep:
    """Resolve every wait against this photo. Pure: `book` goes in untouched.

    `projects` is every project this tick may act on: a project outside it keeps
    its wait exactly as it was. `machine` is the name the entry notice prints.
    `default_provider(project_id, role)` is asked only for a balance the error text
    named no provider for; it is injected so the machine itself never reads AO.
    """
    waits = {pid: _copy_wait(wait) for pid, wait in book.waits.items()}
    # Ordered, not a set: a project this tick does not touch must come back with the
    # same `ignored_failed_turns` order the state file had.
    answered = {pid: list(ids) for pid, ids in book.answered.items()}
    blocked: set[str] = set()
    probes: list[Hecho] = []
    notices: list[EntryNotice] = []
    events: list[Event] = []
    timeline = _quota_timeline(foto)

    for pid in dict.fromkeys((*waits, *timeline)):
        if pid not in projects:
            continue
        wait = _resolve_wait(
            pid,
            waits,
            answered,
            timeline.get(pid, []),
            now,
            default_provider,
            events,
        )
        if wait is None:
            continue
        blocked.add(pid)
        orch = find_live_orchestrator(foto.sessions, pid)
        if wait.notice_pending:
            # The wait stays pending until its own notice is delivered: the caller
            # acknowledges each one as it is sent (see `ack_notice`), so a tick that
            # dies between two notices does not lose the second one.
            notices.append(
                EntryNotice(
                    project_id=pid,
                    fact_key=timbre_keys.quota_enter(pid, wait.source_turn_id),
                    text=entry_text(
                        kind=wait.kind,
                        project_id=pid,
                        machine_name=machine,
                        provider=wait.provider,
                        default_provider=wait.default_provider,
                        resume_at=wait.resume_at,
                        now=now,
                    ),
                )
            )
        if now < wait.next_check or orch is None:
            continue
        probes.append(
            Hecho(
                kind="Q_quota_back",
                project_id=pid,
                target="orchestrator",
                orchestrator_id=orch.id,
                fact_key=_quota_probe_key(pid, wait),
                detected_at=now,
                summary=probe_summary(wait.kind, wait.provider),
            )
        )

    return QuotaStep(
        book=QuotaBook(waits, answered),
        blocked=frozenset(blocked),
        probes=tuple(probes),
        notices=tuple(notices),
        events=tuple(events),
    )


def _resolve_wait(
    pid: str,
    waits: dict[str, QuotaWait],
    answered: dict[str, list[str]],
    turns: list[tuple[datetime, SessionSnapshot, TurnSnapshot]],
    now: datetime,
    default_provider: ProviderLookup,
    events: list[Event],
) -> QuotaWait | None:
    """Bring one project's wait up to date; the local copies are what get mutated."""
    wait = waits.get(pid)
    had_wait = wait is not None
    wait, active = _close_on_healthy_turn(pid, wait, turns, answered, events)
    if wait is None:
        # Closed on a healthy turn, or never opened: the wait must not survive here.
        waits.pop(pid, None)
        active = _recent_failures(active, had_wait, now)
    if not active:
        return wait
    wait = _advance_wait(pid, wait, active, now, default_provider, events)
    waits[pid] = wait
    return wait


def _close_on_healthy_turn(
    pid: str,
    wait: QuotaWait | None,
    turns: list[tuple[datetime, SessionSnapshot, TurnSnapshot]],
    answered: dict[str, list[str]],
    events: list[Event],
) -> tuple[QuotaWait | None, list[tuple[datetime, SessionSnapshot, TurnSnapshot]]]:
    """A completion after the wait closes it and answers every failure it hides."""
    completions = [(at, turn) for at, _, turn in turns if turn.state == "completed"]
    latest_healthy = completions[-1][0] if completions else None
    ignored = set(answered.get(pid, ()))
    failures = [
        (at, session, turn)
        for at, session, turn in turns
        if turn.state == "failed" and turn.id not in ignored
    ]
    active = [item for item in failures if latest_healthy is None or item[0] > latest_healthy]
    if latest_healthy is None:
        return wait, active
    active_ids = {turn.id for _, _, turn in active}
    # Retire every visible failure already answered by a completion, even when it was
    # never observed alone and even if the completion later ages out.
    ignored.update(turn.id for _, _, turn in failures if turn.id not in active_ids)
    if wait is not None and latest_healthy > wait.since:
        healthy = next(turn for at, turn in completions if at > wait.since)
        ignored.update(
            turn_id
            for turn_id in (*wait.seen_turn_ids, wait.source_turn_id)
            if turn_id and turn_id not in active_ids
        )
        wait = None
        events.append(
            Event(
                "quota_wait_exit",
                {"project_id": pid, "reason": "healthy_turn", "turn_id": healthy.id},
            )
        )
    if ignored:
        answered[pid] = sorted(ignored)
    return wait, active


def _recent_failures(
    active: list[tuple[datetime, SessionSnapshot, TurnSnapshot]],
    had_wait: bool,
    now: datetime,
) -> list[tuple[datetime, SessionSnapshot, TurnSnapshot]]:
    """Ignore stale failures at entry; a running turn with output rules out a wait."""
    return [
        item
        for item in active
        if now - item[0] <= QUOTA_ENTRY_WINDOW
        and (had_wait or not _resumed_after_failure(item[1], item[0]))
    ]


def _advance_wait(
    pid: str,
    wait: QuotaWait | None,
    active: list[tuple[datetime, SessionSnapshot, TurnSnapshot]],
    now: datetime,
    default_provider: ProviderLookup,
    events: list[Event],
) -> QuotaWait:
    """Open the wait, or move the existing one: new turns, a new kind, a new hour."""
    stop, stop_session, resume_source = _blocking_stop(active)
    _, session, turn = active[-1]
    entered = wait is None
    if wait is None:
        since, source_session, source_turn = active[0]
        kind = stop.kind if stop is not None else ProviderStopKind.UNKNOWN
        provider = stop.provider if stop is not None else None
        default = None
        if kind is ProviderStopKind.BALANCE and provider is None:
            default = default_provider(pid, (stop_session or session).role)
        wait = QuotaWait(
            since=since,
            source_session_id=source_session.id,
            source_turn_id=source_turn.id,
            resume_at=stop.resume_at if kind is ProviderStopKind.QUOTA_WITH_TIME else None,
            next_check=entry_next_check(kind, since, now),
            notice_pending=True,
            kind=kind,
            provider=provider,
            default_provider=default,
        )
        if wait.resume_at is not None:
            wait.resume_source = resume_source
            # A first hour already spent means this tick is the first touch.
            wait.next_check = max(wait.resume_at, now)

    new_ids = [turn.id for _, _, turn in active if turn.id not in wait.seen_turn_ids]
    wait.seen_turn_ids.extend(new_ids)
    # A later failure that knows less never downgrades the wait: a retry without an
    # hour is expected, and it must not reschedule the cadence.
    kind_changed = stop is not None and supersedes(stop.kind, wait.kind)
    adopted_hour = False
    if kind_changed:
        # The blocker changed under the same wait. Only money wakes David again: a
        # quota hour that moved is not news he can act on.
        wait.kind = stop.kind
        wait.provider = stop.provider
        wait.default_provider = None
        if stop.kind is ProviderStopKind.BALANCE and wait.provider is None:
            wait.default_provider = default_provider(pid, (stop_session or session).role)
        wait.resume_at = None
        wait.resume_source = None
        wait.next_check = entry_next_check(stop.kind, now, now)
        if stop.kind is ProviderStopKind.BALANCE:
            wait.notice_pending = True
        events.append(
            Event(
                "quota_wait_kind",
                {"project_id": pid, "kind": stop.kind.value, "provider": stop.provider},
            )
        )
    if (
        stop is not None
        and stop.kind is ProviderStopKind.QUOTA_WITH_TIME
        and stop.resume_at is not None
        and resume_source is not None
        and (
            wait.resume_source is None
            or resume_source > wait.resume_source
            or (resume_source == wait.resume_source and stop.resume_at != wait.resume_at)
        )
    ):
        adopted_hour = True
        wait.resume_source = resume_source
        wait.resume_at = stop.resume_at
        if stop.resume_at >= now or wait.probe_seq == 0:
            wait.next_check = max(stop.resume_at, now)
    if entered or new_ids or adopted_hour or kind_changed:
        events.append(
            Event(
                "quota_wait_enter" if entered else "quota_wait_update",
                {
                    "project_id": pid,
                    "session_id": session.id,
                    "turn_id": turn.id,
                    "kind": wait.kind.value,
                    "provider": wait.provider,
                    "default_provider": wait.default_provider,
                    "resume_at": (
                        format_utc_timestamp(wait.resume_at)
                        if wait.resume_at is not None else None
                    ),
                    "tz": (
                        QUOTA_TEXT_TZ_LABEL
                        if wait.resume_at is not None
                        else NO_HOUR_LABEL
                    ),
                },
            )
        )
    return wait


def _blocking_stop(
    active: list[tuple[datetime, SessionSnapshot, TurnSnapshot]],
) -> tuple[ProviderStop | None, SessionSnapshot | None, tuple[datetime, str] | None]:
    """The failure that names the blocker, and the failure the hour came from."""
    stop: ProviderStop | None = None
    stop_session: SessionSnapshot | None = None
    resume_source: tuple[datetime, str] | None = None
    newest_unknown: tuple[ProviderStop, SessionSnapshot, tuple[datetime, str]] | None = None
    for failed_at, session, turn in reversed(active):
        # Money outranks everything: only David can clear a balance, so an hour
        # from another provider would promise a return that cannot happen.
        # Otherwise the newest failure that prints an hour names the reason, and
        # a spent hour still counts as evidence of which kind it was.
        candidate = classify_provider_stop(turn.error, failed_at=None)
        if candidate is None:
            continue
        if candidate.kind is ProviderStopKind.BALANCE:
            return candidate, session, (failed_at, turn.id)
        if candidate.kind is ProviderStopKind.QUOTA_WITH_TIME:
            return candidate, session, (failed_at, turn.id)
        if newest_unknown is None:
            newest_unknown = (candidate, session, (failed_at, turn.id))
    if newest_unknown is not None:
        stop, stop_session, resume_source = newest_unknown
    return stop, stop_session, resume_source


def after_probes(
    book: QuotaBook,
    *,
    delivered: Callable[[str], bool],
    projects: frozenset[str],
    now: datetime,
) -> tuple[QuotaBook, tuple[Event, ...]]:
    """Advance a delivered probe 15 minutes; the incident closes on a healthy turn.

    Delivery proves the coordinator heard, not that the quota returned. Closing the
    wait here opened a new incident on the next failed retry, which is how one
    incident sent eight Telegram notices on 2026-11-24.

    Pure: `book` goes in untouched and the caller gets a new one.
    """
    waits = {pid: _copy_wait(wait) for pid, wait in book.waits.items()}
    events: list[Event] = []
    for pid, wait in waits.items():
        if pid not in projects:
            continue
        key = _quota_probe_key(pid, wait)
        if not delivered(key):
            continue
        wait.probe_seq += 1
        wait.next_check = next_check_after_probe(wait.kind, now, wait.resume_at)
        events.append(
            Event(
                "quota_wait_probe_sent",
                {
                    "project_id": pid,
                    "turn_id": wait.source_turn_id,
                    "probe_seq": wait.probe_seq,
                    "next_check": format_utc_timestamp(wait.next_check),
                },
            )
        )
    return QuotaBook(waits, book.answered), tuple(events)


def ack_notice(book: QuotaBook, project_id: str) -> QuotaBook:
    """Mark one entry notice as delivered, leaving every other wait as it was.

    Pure. The caller acks a project right before it sends or queues that project's
    notice, so the acknowledgment is saved with that notice and nothing else: a tick
    that dies between two notices leaves the second one pending for the next tick.
    """
    waits = {pid: _copy_wait(wait) for pid, wait in book.waits.items()}
    wait = waits.get(project_id)
    if wait is None:
        return QuotaBook(waits, book.answered)
    wait.notice_pending = False
    return QuotaBook(waits, book.answered)


def _copy_wait(wait: QuotaWait) -> QuotaWait:
    """A copy whose mutable list is its own, so the received book never changes."""
    return replace(wait, seen_turn_ids=list(wait.seen_turn_ids))


def _quota_timeline(
    foto: Foto,
) -> dict[str, list[tuple[datetime, SessionSnapshot, TurnSnapshot]]]:
    """Group dated quota failures and recoveries in completion order."""
    projects: dict[str, list[tuple[datetime, SessionSnapshot, TurnSnapshot]]] = {}
    for session in foto.sessions:
        if session.is_terminated or not session.project_id:
            continue
        for turn in (*session.completed_turns, *session.failed_turns):
            finished_at = turn.completed_at
            if finished_at is None:
                continue
            if turn.state == "failed" and classify_provider_stop(turn.error) is None:
                continue
            projects.setdefault(session.project_id, []).append((finished_at, session, turn))
    for turns in projects.values():
        turns.sort(key=lambda item: (item[0], item[2].id))
    return projects


def _resumed_after_failure(session: SessionSnapshot, failed_at: datetime) -> bool:
    return (
        session.open_turn is not None
        and session.open_turn.started_at > failed_at
        and session.progress is not None
        and session.progress.last_entry_at >= session.open_turn.started_at
    )


def _quota_probe_key(pid: str, wait: QuotaWait) -> str:
    """The source turn identifies the incident and stays fixed through retries."""
    return timbre_keys.quota_probe(pid, wait.source_turn_id, wait.probe_seq)
