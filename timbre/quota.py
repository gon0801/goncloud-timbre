"""Provider stops: one classifier and the quota state machine.

A turn can fail because a paid provider ran out of quota, which returns at an hour
the error prints, or because it ran out of balance, which returns only when
someone tops the account up. Both can arrive flagged `provider.quota`, so the kind
comes from the error text and from nowhere else.

The kind is what the notice may promise: an hour (quota), no hour (balance), or
that Timbre does not know (anything unrecognised). What that notice prints lives in
`timbre.texts`.

`step`, `after_probes` and `ack_notice` are the whole machine and they are pure:
they read a `QuotaBook`, never change it (the waits themselves are frozen), never
send and never read AO. A
balance with no provider name in its error text asks the injected
`default_provider` for the project's model, which is the one read the caller
performs; everything else the dispatcher needs is returned as notices and events.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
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
from timbre.texts import entry_text, probe_summary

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


def classify_provider_stop(error: str | None) -> ProviderStop | None:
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
    resume_at = _parse_resume(error)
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


def _parse_resume(error: str) -> datetime | None:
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
    return naive.replace(tzinfo=QUOTA_TEXT_TZ).astimezone(timezone.utc) + QUOTA_GRACE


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


# -- the persisted piece ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class QuotaWait:
    """A project held while one of its providers is stopped, whatever the kind.

    The source turn anchors probe keys. The kind decides what the notice may
    promise and how often the coordinator is touched; the hour, when there is one,
    can come from a later failure than the source turn.

    Frozen: a book that was already handed to the dispatcher can never be changed
    through one of its waits, so `step`, `after_probes` and `ack_notice` return new
    values instead of writing through the ones they were given.
    """

    since: datetime
    source_session_id: str
    source_turn_id: str
    resume_at: datetime | None
    next_check: datetime
    seen_turn_ids: tuple[str, ...] = ()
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
            tuple(i for i in seen_raw if isinstance(i, str))
            if isinstance(seen_raw, list)
            else ()
        )
        if not seen_turn_ids and source_turn_id:
            seen_turn_ids = (source_turn_id,)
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


@dataclass(frozen=True, slots=True)
class QuotaBook:
    """Provider waits and the failures already answered (before `quota_wait`, `ignored_failed_turns`).

    `answered` keeps the order the state file had: the v1 -> v2 -> v1 round trip must
    give back the same list, so it is a tuple and not a set, and `answered_for` is the
    set view the machine needs. The book is frozen: a new one is built per tick, and
    no caller can change the waits through it.
    """

    waits: dict[str, QuotaWait] = field(default_factory=dict)
    answered: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "waits", dict(self.waits))
        object.__setattr__(
            self,
            "answered",
            {pid: tuple(dict.fromkeys(ids)) for pid, ids in self.answered.items()},
        )

    def is_empty(self) -> bool:
        return not self.waits

    def projects(self) -> tuple[str, ...]:
        return tuple(self.waits)

    def get(self, project_id: str) -> QuotaWait | None:
        return self.waits.get(project_id)

    def answered_for(self, project_id: str) -> frozenset[str]:
        return frozenset(self.answered.get(project_id, ()))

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
    entered: frozenset[str]
    probes: tuple[Hecho, ...]
    notices: tuple[EntryNotice, ...]
    events: tuple[Event, ...]


ProviderLookup = Callable[[str, str], str | None]


@dataclass(frozen=True, slots=True)
class _Failure:
    """One failed turn that reports a provider stop, classified once at the frontier."""

    at: datetime
    session: SessionSnapshot
    turn: TurnSnapshot
    stop: ProviderStop


@dataclass(frozen=True, slots=True)
class _Timeline:
    """One project's turns in completion order: healthy completions and provider failures."""

    completions: tuple[tuple[datetime, TurnSnapshot], ...] = ()
    failures: tuple[_Failure, ...] = ()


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
    # A shallow copy of the map: the waits themselves are frozen, so a project this
    # tick does not touch comes back as the same value it went in with.
    waits = dict(book.waits)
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
            timeline.get(pid, _Timeline()),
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
        entered=_entered(events),
        probes=tuple(probes),
        notices=tuple(notices),
        events=tuple(events),
    )


def _entered(events: list[Event]) -> frozenset[str]:
    """The projects that opened their wait this tick, read once for both consumers."""
    return frozenset(
        event.fields["project_id"]
        for event in events
        if event.name == "quota_wait_enter"
    )


def _resolve_wait(
    pid: str,
    waits: dict[str, QuotaWait],
    answered: dict[str, list[str]],
    timeline: _Timeline,
    now: datetime,
    default_provider: ProviderLookup,
    events: list[Event],
) -> QuotaWait | None:
    """Bring one project's wait up to date; the local map is where the new one lands."""
    wait = waits.get(pid)
    had_wait = wait is not None
    wait, active = _close_on_healthy_turn(pid, wait, timeline, answered, events)
    if wait is None:
        # Closed on a healthy turn, or never opened: the wait must not survive here.
        waits.pop(pid, None)
        active = _recent_failures(active, had_wait, now)
    if not active:
        return wait
    blocker = _blocking_stop(active)
    if wait is None:
        wait, decided = _open_wait(pid, active, blocker, now, default_provider)
    else:
        wait, decided = _update_wait(pid, wait, active, blocker, now, default_provider)
    events.extend(decided)
    waits[pid] = wait
    return wait


def _close_on_healthy_turn(
    pid: str,
    wait: QuotaWait | None,
    timeline: _Timeline,
    answered: dict[str, list[str]],
    events: list[Event],
) -> tuple[QuotaWait | None, list[_Failure]]:
    """A completion after the wait closes it and answers every failure it hides."""
    completions = timeline.completions
    latest_healthy = completions[-1][0] if completions else None
    ignored = set(answered.get(pid, ()))
    failures = [item for item in timeline.failures if item.turn.id not in ignored]
    active = [
        item for item in failures if latest_healthy is None or item.at > latest_healthy
    ]
    if latest_healthy is None:
        return wait, active
    active_ids = {item.turn.id for item in active}
    # Retire every visible failure already answered by a completion, even when it was
    # never observed alone and even if the completion later ages out.
    ignored.update(item.turn.id for item in failures if item.turn.id not in active_ids)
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
    active: list[_Failure],
    had_wait: bool,
    now: datetime,
) -> list[_Failure]:
    """Ignore stale failures at entry; a running turn with output rules out a wait."""
    return [
        item
        for item in active
        if now - item.at <= QUOTA_ENTRY_WINDOW
        and (had_wait or not _resumed_after_failure(item.session, item.at))
    ]


def _open_wait(
    pid: str,
    active: list[_Failure],
    blocker: _Failure,
    now: datetime,
    default_provider: ProviderLookup,
) -> tuple[QuotaWait, tuple[Event, ...]]:
    """The wait a project starts with, and the one event that announces it."""
    first = active[0]
    newest = active[-1]
    stop = blocker.stop
    kind = stop.kind
    provider = stop.provider
    default = None
    if kind is ProviderStopKind.BALANCE and provider is None:
        default = default_provider(pid, blocker.session.role)
    resume_at = stop.resume_at if kind is ProviderStopKind.QUOTA_WITH_TIME else None
    wait = QuotaWait(
        since=first.at,
        source_session_id=first.session.id,
        source_turn_id=first.turn.id,
        resume_at=resume_at,
        next_check=entry_next_check(kind, first.at, now),
        seen_turn_ids=tuple(item.turn.id for item in active),
        notice_pending=True,
        kind=kind,
        provider=provider,
        default_provider=default,
    )
    if resume_at is not None:
        # A first hour already spent means this tick is the first touch.
        wait = replace(
            wait,
            resume_source=(blocker.at, blocker.turn.id),
            next_check=max(resume_at, now),
        )
    return wait, (
        _quota_wait_event(
            "quota_wait_enter", pid, newest.session.id, newest.turn.id, wait
        ),
    )


def _update_wait(
    pid: str,
    wait: QuotaWait,
    active: list[_Failure],
    blocker: _Failure,
    now: datetime,
    default_provider: ProviderLookup,
) -> tuple[QuotaWait, tuple[Event, ...]]:
    """Absorb a new failure or a new hour into the wait already on disk."""
    newest = active[-1]
    events: list[Event] = []
    new_ids = tuple(
        item.turn.id for item in active if item.turn.id not in wait.seen_turn_ids
    )
    if new_ids:
        wait = replace(wait, seen_turn_ids=wait.seen_turn_ids + new_ids)
    # A later failure that knows less never downgrades the wait: a retry without an
    # hour is expected, and it must not reschedule the cadence.
    stop = blocker.stop
    kind_changed = supersedes(stop.kind, wait.kind)
    if kind_changed:
        # The blocker changed under the same wait. Only money wakes David again: a
        # quota hour that moved is not news he can act on.
        default = None
        if stop.kind is ProviderStopKind.BALANCE and stop.provider is None:
            default = default_provider(pid, blocker.session.role)
        wait = replace(
            wait,
            kind=stop.kind,
            provider=stop.provider,
            default_provider=default,
            resume_at=None,
            resume_source=None,
            next_check=entry_next_check(stop.kind, now, now),
            notice_pending=wait.notice_pending or stop.kind is ProviderStopKind.BALANCE,
        )
        events.append(
            Event(
                "quota_wait_kind",
                {"project_id": pid, "kind": stop.kind.value, "provider": stop.provider},
            )
        )
    resume_source = (blocker.at, blocker.turn.id)
    adopted_hour = (
        stop.kind is ProviderStopKind.QUOTA_WITH_TIME
        and stop.resume_at is not None
        and (
            wait.resume_source is None
            or resume_source > wait.resume_source
            or (resume_source == wait.resume_source and stop.resume_at != wait.resume_at)
        )
    )
    if adopted_hour:
        moved = stop.resume_at >= now or wait.probe_seq == 0
        wait = replace(
            wait,
            resume_source=resume_source,
            resume_at=stop.resume_at,
            next_check=(max(stop.resume_at, now) if moved else wait.next_check),
        )
    if new_ids or adopted_hour or kind_changed:
        events.append(
            _quota_wait_event(
                "quota_wait_update", pid, newest.session.id, newest.turn.id, wait
            )
        )
    return wait, tuple(events)


def _quota_wait_event(
    name: str,
    pid: str,
    session_id: str,
    turn_id: str,
    wait: QuotaWait,
) -> Event:
    """The fields entry and update events share, in the order events.jsonl had."""
    return Event(
        name,
        {
            "project_id": pid,
            "session_id": session_id,
            "turn_id": turn_id,
            "kind": wait.kind.value,
            "provider": wait.provider,
            "default_provider": wait.default_provider,
            "resume_at": (
                format_utc_timestamp(wait.resume_at) if wait.resume_at is not None else None
            ),
            "tz": QUOTA_TEXT_TZ_LABEL if wait.resume_at is not None else NO_HOUR_LABEL,
        },
    )


def _blocking_stop(active: list[_Failure]) -> _Failure:
    """The failure that names the blocker: money, then the hour, then the newest unknown.

    `_KIND_RANK` puts a balance above an hour and an hour above an unknown. The
    `(at, turn.id)` tail keeps today's tie when the same kind failed more than once:
    `active` is ordered by `(completed_at, turn.id)`, so the largest tail is the
    newest failure and, on an equal completion, the largest turn id.
    """
    return max(
        active,
        key=lambda item: (_KIND_RANK[item.stop.kind], item.at, item.turn.id),
    )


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
    waits = dict(book.waits)
    events: list[Event] = []
    for pid, wait in book.waits.items():
        if pid not in projects:
            continue
        key = _quota_probe_key(pid, wait)
        if not delivered(key):
            continue
        advanced = replace(
            wait,
            probe_seq=wait.probe_seq + 1,
            next_check=next_check_after_probe(wait.kind, now, wait.resume_at),
        )
        waits[pid] = advanced
        events.append(
            Event(
                "quota_wait_probe_sent",
                {
                    "project_id": pid,
                    "turn_id": advanced.source_turn_id,
                    "probe_seq": advanced.probe_seq,
                    "next_check": format_utc_timestamp(advanced.next_check),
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
    waits = dict(book.waits)
    wait = waits.get(project_id)
    if wait is None:
        return QuotaBook(waits, book.answered)
    waits[project_id] = replace(wait, notice_pending=False)
    return QuotaBook(waits, book.answered)


def _quota_timeline(foto: Foto) -> dict[str, _Timeline]:
    """Group dated completions and provider failures in completion order.

    Each failed turn is classified once here, so the blocker is chosen from typed
    `_Failure`s and no caller classifies the same error again.
    """
    completions: dict[str, list[tuple[datetime, TurnSnapshot]]] = {}
    failures: dict[str, list[_Failure]] = {}
    order: dict[str, None] = {}
    for session in foto.sessions:
        if session.is_terminated or not session.project_id:
            continue
        for turn in (*session.completed_turns, *session.failed_turns):
            finished_at = turn.completed_at
            if finished_at is None:
                continue
            if turn.state == "failed":
                stop = classify_provider_stop(turn.error)
                if stop is None:
                    continue
                failures.setdefault(session.project_id, []).append(
                    _Failure(finished_at, session, turn, stop)
                )
            elif turn.state == "completed":
                completions.setdefault(session.project_id, []).append((finished_at, turn))
            else:
                continue
            # The first qualifying turn records the project, so two waits entering
            # on one tick keep the order their sessions had.
            order.setdefault(session.project_id, None)
    for items in completions.values():
        items.sort(key=lambda item: (item[0], item[1].id))
    for items in failures.values():
        items.sort(key=lambda item: (item.at, item.turn.id))
    return {
        pid: _Timeline(
            tuple(completions.get(pid, ())),
            tuple(failures.get(pid, ())),
        )
        for pid in order
    }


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
