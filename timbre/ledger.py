"""The one owner of Timbre's persistent state (`state.json`).

`state.json` is version 2. The delivery ledger (`Marks`, `AlertQueue`, `Attention`,
`QuotaBook`) keeps the names of the pieces whose shape did not change; the edge
memory (F9 sessions, F2b CI, F7 cuts) is a typed `Baseline`, and the F1 anchors live
in one map.

A `version: 1` file found on disk is a cold start, never a corruption: its pieces
that share a name with v2 are kept, the baseline starts empty (so no F9 is invented
on the first tick) and the ledger asks for the one `remigrated_v1` warning per file
fingerprint. A version this code does not know is still a `state_error`.
"""

from __future__ import annotations

from collections.abc import Callable, Container, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
import json
from pathlib import Path
from typing import Any

from timbre import keys
from timbre.baseline import (
    Baseline,
    CutMemo,
    F1Anchor,
    _parse_optional,
    resolve_anchors,
)
from timbre.marks import Mark, Marks
from timbre.models import (
    format_utc_timestamp,
)
from timbre.quota import QuotaBook, QuotaWait
from timbre.store import (
    StateCorruptionError,
    atomic_write_json,
)

STATE_VERSION = 2


# -- delivery ledger ---------------------------------------------------------------


@dataclass
class QueuedAlert:
    """A Telegram that failed and waits for the next tick (before `pending_david_alerts`)."""

    fact_key: str
    text: str
    queued_at: datetime | None
    kind: str | None
    project_id: str | None
    sticky: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_key": self.fact_key,
            "text": self.text,
            "queued_at": (
                format_utc_timestamp(self.queued_at) if self.queued_at is not None else None
            ),
            "kind": self.kind,
            "project_id": self.project_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QueuedAlert:
        key = data.get("fact_key")
        text = data.get("text")
        kind = data.get("kind")
        pid = data.get("project_id")
        # A queued alert written before `sticky` existed carries it in its kind: a
        # nonstandard alert stays sticky on the way back.
        sticky = kind in ("waiting_input_activity", "unknown_activity")
        return cls(
            fact_key=key if isinstance(key, str) else "",
            text=text if isinstance(text, str) else "",
            queued_at=_parse_optional(data.get("queued_at")),
            kind=kind if isinstance(kind, str) else None,
            project_id=pid if isinstance(pid, str) else None,
            sticky=sticky,
        )


class AlertPhase(Enum):
    """When in the tick a queued alert may be tried again."""

    EARLY = 1  # before reading AO: nothing it needs depends on the current state
    AFTER_FOTO = 2  # quota_wait: only once a live coordinator of the project is known
    AFTER_QUOTA = 3  # F5: dropped if the project is waiting for a provider


# The phase each kind belongs to, and EARLY for everything else. This is what the
# three calls with `skip_kinds`/`only_kinds` used to spell out at each site.
PHASE_BY_KIND: dict[str, AlertPhase] = {
    "quota_wait": AlertPhase.AFTER_FOTO,
    "F5_stalled_2h": AlertPhase.AFTER_QUOTA,
}


@dataclass(frozen=True, slots=True)
class RetryContext:
    """What the tick knows when it reaches one phase of the queue."""

    only: Container[str] | None = None
    unread: frozenset[str] = frozenset()
    silenced: frozenset[str] = frozenset()
    blocked: frozenset[str] = frozenset()
    live_orchestrators: frozenset[str] = frozenset()

    def allows(self, project_id: str) -> bool:
        return project_id not in self.unread and (
            self.only is None or project_id in self.only
        )


class RetryAction(str, Enum):
    SEND = "send"
    DROP = "drop"
    WAIT = "wait"


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """What one phase does with one queued alert; `reason` is the discard event."""

    alert: QueuedAlert
    action: RetryAction
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class RetryBatch:
    """One phase of the queue, in queue order: what to send, discard and leave."""

    decisions: tuple[RetryDecision, ...]

    @property
    def send(self) -> tuple[QueuedAlert, ...]:
        return tuple(d.alert for d in self.decisions if d.action is RetryAction.SEND)

    @property
    def dropped(self) -> tuple[tuple[QueuedAlert, str], ...]:
        return tuple(
            (d.alert, d.reason) for d in self.decisions
            if d.action is RetryAction.DROP and d.reason is not None
        )

    @property
    def waiting(self) -> tuple[QueuedAlert, ...]:
        return tuple(d.alert for d in self.decisions if d.action is RetryAction.WAIT)


class AlertQueue:
    """The queued David alerts, with the one check every sender needs."""

    def __init__(self, alerts: list[QueuedAlert] | None = None) -> None:
        self._alerts: list[QueuedAlert] = list(alerts or [])

    def __len__(self) -> int:
        return len(self._alerts)

    def __bool__(self) -> bool:
        return bool(self._alerts)

    def entries(self) -> tuple[QueuedAlert, ...]:
        return tuple(self._alerts)

    def queued(self, fact_key: str) -> bool:
        return any(alert.fact_key == fact_key for alert in self._alerts)

    def push(self, alert: QueuedAlert) -> None:
        self._alerts.append(alert)

    def replace(self, alerts: list[QueuedAlert]) -> None:
        self._alerts = list(alerts)

    def to_list(self) -> list[dict[str, Any]]:
        return [alert.to_dict() for alert in self._alerts]

    def due(self, phase: AlertPhase, ctx: RetryContext) -> RetryBatch:
        """Classify every queued alert for one phase of the tick.

        Only the alerts whose kind maps to `phase` are candidates; the rest wait for
        their own phase. An alert whose project this tick may not touch waits too;
        one with no key or no text is discarded silently, as it always was. A
        `quota_wait` waits for a live coordinator, then a project in a provider wait
        or a silenced one discards its alert.
        """
        decisions: list[RetryDecision] = []
        for alert in self._alerts:
            if PHASE_BY_KIND.get(alert.kind or "", AlertPhase.EARLY) is not phase:
                decisions.append(RetryDecision(alert, RetryAction.WAIT))
                continue
            pid = alert.project_id
            if isinstance(pid, str) and not ctx.allows(pid):
                decisions.append(RetryDecision(alert, RetryAction.WAIT))
                continue
            if alert.kind == "quota_wait" and (
                not isinstance(pid, str) or pid not in ctx.live_orchestrators
            ):
                decisions.append(RetryDecision(alert, RetryAction.WAIT))
                continue
            if not alert.fact_key or not alert.text:
                decisions.append(RetryDecision(alert, RetryAction.DROP))
                continue
            if isinstance(pid, str) and pid in ctx.blocked:
                decisions.append(
                    RetryDecision(alert, RetryAction.DROP, "david_alert_dropped_quota_wait")
                )
                continue
            if isinstance(pid, str) and pid in ctx.silenced:
                decisions.append(
                    RetryDecision(alert, RetryAction.DROP, "david_alert_dropped_silenced")
                )
                continue
            decisions.append(RetryDecision(alert, RetryAction.SEND))
        return RetryBatch(tuple(decisions))


@dataclass(frozen=True)
class WakeCheck:
    """A wake notice waiting for the coordinator's turn (before `last_alert_check[pid]`)."""

    orch_id: str | None
    fact_key: str | None
    sent_at: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_key": self.fact_key,
            "sent_at": format_utc_timestamp(self.sent_at) if self.sent_at is not None else None,
            "orch_id": self.orch_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WakeCheck:
        fact_key = data.get("fact_key")
        orch = data.get("orch_id")
        return cls(
            orch_id=orch if isinstance(orch, str) else None,
            fact_key=fact_key if isinstance(fact_key, str) else None,
            sent_at=_parse_optional(data.get("sent_at")),
        )


class Attention:
    """Wake checks and the unanswered streak (before `last_alert_check`, `unanswered_streak`)."""

    def __init__(
        self,
        checks: Mapping[str, WakeCheck] | None = None,
        streaks: Mapping[str, int] | None = None,
    ) -> None:
        self._checks: dict[str, WakeCheck] = dict(checks or {})
        self._streaks: dict[str, int] = dict(streaks or {})

    def checks(self) -> tuple[tuple[str, WakeCheck], ...]:
        return tuple(self._checks.items())

    def waiting(self, project_id: str) -> bool:
        return project_id in self._checks

    def streak(self, project_id: str) -> int:
        return self._streaks.get(project_id, 0)

    def note_sent(self, project_id: str, check: WakeCheck, *, counts: bool = True) -> None:
        self._checks[project_id] = check
        if counts:
            self._streaks[project_id] = self._streaks.get(project_id, 0) + 1

    def confirmed(self, project_id: str) -> None:
        self._streaks[project_id] = 0
        self._checks.pop(project_id, None)

    def forget(self, project_id: str) -> None:
        self._checks.pop(project_id, None)

    def reset(self, project_id: str) -> None:
        self._streaks[project_id] = 0
        self._checks.pop(project_id, None)

    def to_checks(self) -> dict[str, Any]:
        return {pid: check.to_dict() for pid, check in self._checks.items()}

    def to_streaks(self) -> dict[str, int]:
        return dict(self._streaks)


# -- the ledger --------------------------------------------------------------------


def _raw_map(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = data.get(name)
    return value if isinstance(value, Mapping) else {}


def _raw_list(data: Mapping[str, Any], name: str) -> list[Any]:
    value = data.get(name)
    return value if isinstance(value, list) else []


@dataclass
class Ledger:
    """Everything `state.json` holds, through one typed surface."""

    marks: Marks = field(default_factory=Marks)
    alerts: AlertQueue = field(default_factory=AlertQueue)
    attention: Attention = field(default_factory=Attention)
    quota: QuotaBook = field(default_factory=QuotaBook)
    baseline: Baseline = field(default_factory=Baseline)
    f1_anchors: dict[str, F1Anchor] = field(default_factory=dict)
    unreadable_since: dict[str, str] = field(default_factory=dict)
    source_version: int = STATE_VERSION
    # Bookkeeping for the one warning a version 1 file earns, never persisted.
    remigrated_v1: bool = False
    remigrated_fingerprint: str | None = None
    event_sink: Callable[[dict[str, Any]], None] | None = None

    # -- load / save -----------------------------------------------------------------

    @classmethod
    def load(cls, path: Path) -> Ledger:
        if not path.is_file():
            return cls()
        try:
            payload = json.loads(path.read_text(encoding="utf-8").lstrip("\ufeff"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise StateCorruptionError(path, str(exc)) from exc
        if not isinstance(payload, Mapping):
            raise StateCorruptionError(
                path, f"expected JSON object, got {type(payload).__name__}"
            )
        version = payload.get("version", STATE_VERSION)
        if isinstance(version, bool) or not isinstance(version, int) or version not in (1, 2):
            raise StateCorruptionError(path, f"unknown state version {version!r}")
        ledger = cls.from_dict(payload, path=path)
        ledger.source_version = version
        if version == 1:
            # A version 1 file is a cold start, never a `state_error`: deleting it
            # would resend everything still in force. The warning is decided before
            # the first write turns it into version 2, so its evidence is not lost.
            ledger.remigrated_v1 = True
            ledger.remigrated_fingerprint = _file_fingerprint(path)
        return ledger

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, path: Path | None = None) -> Ledger:
        version = data.get("version", STATE_VERSION)
        if isinstance(version, bool) or not isinstance(version, int) or version not in (1, 2):
            raise StateCorruptionError(
                path or Path("state.json"), f"unknown state version {version!r}"
            )
        sent_raw = _raw_map(data, "sent_keys")
        marks = Marks(
            {
                key: Mark.from_dict(value)
                for key, value in sent_raw.items()
                if isinstance(key, str) and isinstance(value, Mapping)
            }
        )
        alerts = AlertQueue(
            [
                QueuedAlert.from_dict(item)
                for item in _raw_list(data, "pending_david_alerts")
                if isinstance(item, Mapping)
            ]
        )
        checks = {
            pid: WakeCheck.from_dict(value)
            for pid, value in _raw_map(data, "last_alert_check").items()
            if isinstance(pid, str) and isinstance(value, Mapping)
        }
        streaks = {
            pid: value
            for pid, value in _raw_map(data, "unanswered_streak").items()
            if isinstance(pid, str) and isinstance(value, int) and not isinstance(value, bool)
        }
        waits: dict[str, QuotaWait] = {}
        for pid, value in _raw_map(data, "quota_wait").items():
            if not isinstance(pid, str) or not isinstance(value, Mapping):
                continue
            wait = QuotaWait.from_dict(value)
            if wait is not None:
                waits[pid] = wait
        answered = {
            pid: [item for item in ids if isinstance(item, str)]
            for pid, ids in _raw_map(data, "ignored_failed_turns").items()
            if isinstance(pid, str) and isinstance(ids, list)
        }
        # A version 1 file has no baseline or anchors: both start empty, so the
        # first observation adopts every id instead of inventing an F9.
        raw_baseline = data.get("baseline")
        baseline = (
            Baseline.from_dict(raw_baseline)
            if version == STATE_VERSION and isinstance(raw_baseline, Mapping)
            else Baseline()
        )
        anchors: dict[str, F1Anchor] = {}
        if version == STATE_VERSION:
            for session_id, value in _raw_map(data, "f1_anchors").items():
                if not isinstance(session_id, str) or not isinstance(value, Mapping):
                    continue
                anchor = F1Anchor.from_dict(value)
                if anchor is not None:
                    anchors[session_id] = anchor
        unreadable = {
            key: value
            for key, value in _raw_map(data, "unreadable_since").items()
            if isinstance(key, str) and isinstance(value, str)
        }
        return cls(
            marks=marks,
            alerts=alerts,
            attention=Attention(checks, streaks),
            quota=QuotaBook(waits, answered),
            baseline=baseline,
            f1_anchors=anchors,
            unreadable_since=unreadable,
            source_version=STATE_VERSION,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": STATE_VERSION,
            "sent_keys": self.marks.to_dict(),
            "pending_david_alerts": self.alerts.to_list(),
            "last_alert_check": self.attention.to_checks(),
            "unanswered_streak": self.attention.to_streaks(),
            "quota_wait": self.quota.to_waits(),
            "ignored_failed_turns": self.quota.to_answered(),
            "baseline": self.baseline.to_dict(),
            "f1_anchors": {
                session_id: anchor.to_dict()
                for session_id, anchor in sorted(self.f1_anchors.items())
            },
        }
        if self.unreadable_since:
            payload["unreadable_since"] = dict(self.unreadable_since)
        return payload

    def save(self, path: Path) -> None:
        """Write version 2; the first real save of a version 1 file leaves it behind."""
        atomic_write_json(path, self.to_dict())
        self.source_version = STATE_VERSION

    def _emit(self, event: dict[str, Any]) -> None:
        if self.event_sink is not None:
            self.event_sink(event)

    # -- anchors ---------------------------------------------------------------------

    def absorb_anchors(self, keys_: tuple[str, ...], *, at: datetime) -> None:
        """Move the in-flight F1 anchor of each just-confirmed F9 into the ledger."""
        for key in keys_:
            mark = self.marks.get(key)
            if mark is None or mark.anchor is None:
                continue
            parsed = keys.parse_f9(key)
            if parsed is None:
                continue
            session_id = parsed[1]
            self.f1_anchors[session_id] = replace(mark.anchor, sent_at=at)
            mark.anchor = None

    # -- pieces whose decision still uses v1 names -----------------------------------

    def nonstandard_notified(self, key: str) -> bool:
        """The sticky mark is the only memory a nonstandard alert needs."""
        return self.marks.sticky(key)

    def mark_nonstandard_notified(self, key: str, at: datetime) -> None:
        mark = self.marks.get(key)
        if mark is not None:
            mark.sticky = True

    def covered_spell(self, session_id: str) -> str | None:
        """The newest idle spell a delivered notice spoke for, if any."""
        found: tuple[datetime | None, str] | None = None
        for key, mark in self.marks.items():
            if mark.status != "sent":
                continue
            parsed = keys.parse_f1(key)
            spells: list[tuple[str, str]] = []
            if parsed is not None and parsed[1] == session_id:
                spells.append((parsed[1], parsed[2]))
            for fact_key in mark.spoken_for:
                other = keys.parse_f1(fact_key)
                if other is not None and other[1] == session_id:
                    spells.append((other[1], other[2]))
            for _, spell in spells:
                stamp = _parse_optional(spell)
                if found is None or (stamp is not None and (found[0] is None or stamp > found[0])):
                    found = (stamp, spell)
        return found[1] if found is not None else None

    def pending_cut(self, key: str) -> dict[str, Any] | None:
        memo = self.baseline.cuts.get(key)
        return memo.to_dict() if memo is not None else None

    def cuts_items(self) -> tuple[tuple[str, dict[str, Any]], ...]:
        return tuple((key, memo.to_dict()) for key, memo in self.baseline.cuts.items())

    def pending_cut_keys(self) -> tuple[str, ...]:
        return tuple(self.baseline.cuts)

    def unreadable_at(self, project_id: str) -> str | None:
        return self.unreadable_since.get(project_id)

    def note_unreadable(self, project_id: str, at: datetime) -> None:
        self.unreadable_since[project_id] = format_utc_timestamp(at)

    def clear_unreadable(self, project_id: str) -> None:
        self.unreadable_since.pop(project_id, None)

    def unreadable_projects(self) -> tuple[str, ...]:
        return tuple(self.unreadable_since)

    def prune(self, now: datetime) -> None:
        self.marks.prune(now)

    def record_david_alert(self, key: str, *, kind: str, at: datetime, sticky: bool = False) -> None:
        self.marks.record_david(key, kind=kind, at=at, sticky=sticky)
        if sticky:
            # The sticky mark is the only memory; keep the one writer of that flag.
            self.mark_nonstandard_notified(key, at)


def _file_fingerprint(path: Path) -> str:
    import hashlib

    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "unreadable"
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    return f"{resolved}:sha256:{digest}"
