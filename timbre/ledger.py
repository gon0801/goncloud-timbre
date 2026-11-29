"""The one owner of Timbre's persistent state (`state.json`).

PR4 keeps the v1 JSON shape byte for byte: this module decides who writes the
file, not what it holds. Every persistent map is private here; the rest of the
package reads and writes state through the typed pieces below, so no other module
indexes `sent_keys`, `quota_wait` or the rest.

Loading tolerates what v1 already stored (a mark without `status` or
`updated_at` is kept, fields Timbre does not know travel in `Mark.extra`), accepts
version 1 and version 2, and refuses any other version instead of reading it
blind. Saving always writes `version: 1`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Mapping

from timbre.models import format_utc_timestamp, parse_utc_timestamp
from timbre.state import QuotaWait, StateCorruptionError, atomic_write_json

STATE_VERSION = 1
SENT_KEY_TTL_DAYS = 7

# v1 fields written in the order the v1 writer inserted them, so a round trip
# keeps the file byte for byte. Unknown fields (`nota` on Gon-PC) go last.
_MARK_FIELDS = (
    "status",
    "updated_at",
    "target",
    "kind",
    "client_message_id",
    "orch_id",
    "covered",
    "covered_idle",
    "f1_baseline",
    "recover_failures",
)
# Fields a v2 mark may carry that v1 has no place for; a v2 load ignores them.
_V2_ONLY_MARK_FIELDS = frozenset({"spoken_for", "sticky", "anchor"})


def _parse_optional(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_utc_timestamp(value)
    except ValueError:
        return None


def _entry_timestamp(mark: Mark) -> datetime | None:
    """The date v1 pruned by: `updated_at`, then `sent_at`, then `created_at`."""
    if mark.updated_at is not None:
        return mark.updated_at
    for name in ("sent_at", "created_at"):
        parsed = _parse_optional(mark.extra.get(name))
        if parsed is not None:
            return parsed
    return None


@dataclass
class Mark:
    """One delivered fact (before `sent_keys[key]`)."""

    status: str | None = None
    updated_at: datetime | None = None
    target: str | None = None
    kind: str | None = None
    client_message_id: str | None = None
    orch_id: str | None = None
    covered: tuple[str, ...] = ()
    covered_idle: dict[str, str] = field(default_factory=dict)
    f1_baseline: dict[str, Any] | None = None
    recover_failures: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.status is not None:
            payload["status"] = self.status
        if self.updated_at is not None:
            payload["updated_at"] = format_utc_timestamp(self.updated_at)
        if self.target is not None:
            payload["target"] = self.target
        if self.kind is not None:
            payload["kind"] = self.kind
        if self.client_message_id is not None:
            payload["client_message_id"] = self.client_message_id
        if self.orch_id is not None:
            payload["orch_id"] = self.orch_id
        if self.covered:
            payload["covered"] = list(self.covered)
        if self.covered_idle or self.status == "pending_send":
            payload["covered_idle"] = dict(self.covered_idle)
        if self.f1_baseline is not None:
            payload["f1_baseline"] = dict(self.f1_baseline)
        if self.recover_failures:
            payload["recover_failures"] = self.recover_failures
        for key, value in self.extra.items():
            payload.setdefault(key, value)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, drop_v2_fields: bool = False) -> Mark:
        status = data.get("status")
        target = data.get("target")
        kind = data.get("kind")
        cid = data.get("client_message_id")
        orch = data.get("orch_id")
        covered_raw = data.get("covered")
        covered = (
            tuple(item for item in covered_raw if isinstance(item, str))
            if isinstance(covered_raw, list)
            else ()
        )
        covered_idle_raw = data.get("covered_idle")
        covered_idle = (
            {str(k): str(v) for k, v in covered_idle_raw.items() if isinstance(v, str)}
            if isinstance(covered_idle_raw, Mapping)
            else {}
        )
        baseline_raw = data.get("f1_baseline")
        baseline = dict(baseline_raw) if isinstance(baseline_raw, Mapping) else None
        failures_raw = data.get("recover_failures")
        failures = (
            failures_raw
            if isinstance(failures_raw, int) and not isinstance(failures_raw, bool)
            else 0
        )
        extra = {
            key: value
            for key, value in data.items()
            if key not in _MARK_FIELDS and not (drop_v2_fields and key in _V2_ONLY_MARK_FIELDS)
        }
        return cls(
            status=status if isinstance(status, str) else None,
            updated_at=_parse_optional(data.get("updated_at")),
            target=target if isinstance(target, str) else None,
            kind=kind if isinstance(kind, str) else None,
            client_message_id=cid if isinstance(cid, str) else None,
            orch_id=orch if isinstance(orch, str) else None,
            covered=covered,
            covered_idle=covered_idle,
            f1_baseline=baseline,
            recover_failures=failures,
            extra=extra,
        )


class Marks:
    """The only writer of `sent_keys`."""

    def __init__(self, marks: Mapping[str, Mark] | None = None) -> None:
        self._marks: dict[str, Mark] = dict(marks or {})

    def __len__(self) -> int:
        return len(self._marks)

    def __contains__(self, key: object) -> bool:
        return key in self._marks

    def keys(self) -> tuple[str, ...]:
        return tuple(self._marks)

    def items(self) -> tuple[tuple[str, Mark], ...]:
        return tuple(self._marks.items())

    def get(self, key: str) -> Mark | None:
        return self._marks.get(key)

    def status(self, key: str) -> str | None:
        mark = self._marks.get(key)
        return mark.status if mark is not None else None

    def delivered(self, key: str) -> bool:
        return self.status(key) == "sent"

    def recovery_cid(self, key: str) -> str | None:
        mark = self._marks.get(key)
        if mark is None or mark.status != "pending_send":
            return None
        return mark.client_message_id

    def covered(self, key: str, fallback: tuple[str, ...]) -> tuple[str, ...]:
        mark = self._marks.get(key)
        return mark.covered if mark is not None and mark.covered else fallback

    def covered_spell(self, key: str) -> dict[str, str]:
        mark = self._marks.get(key)
        return dict(mark.covered_idle) if mark is not None else {}

    def begin(
        self,
        keys: tuple[str, ...],
        *,
        cid: str,
        orch_id: str,
        at: datetime,
        covered: tuple[str, ...],
        covered_idle: Mapping[str, str],
        baselines: Mapping[str, Mapping[str, Any]],
    ) -> None:
        for key in keys:
            self._marks[key] = Mark(
                status="pending_send",
                updated_at=at,
                client_message_id=cid,
                orch_id=orch_id,
                covered=covered,
                covered_idle=dict(covered_idle),
                f1_baseline=dict(baselines[key]) if key in baselines else None,
            )

    def confirm(self, keys: tuple[str, ...], *, cid: str, orch_id: str, at: datetime) -> None:
        for key in keys:
            prior = self._marks.get(key)
            baseline = prior.f1_baseline if prior is not None else None
            self._marks[key] = Mark(
                status="sent",
                updated_at=at,
                client_message_id=cid,
                orch_id=orch_id,
                f1_baseline=dict(baseline) if baseline is not None else None,
            )

    def record_david(self, key: str, *, kind: str, at: datetime) -> None:
        self._marks[key] = Mark(status="sent", updated_at=at, target="david", kind=kind)

    def f1_baseline(self, key: str) -> Mapping[str, Any] | None:
        mark = self._marks.get(key)
        return mark.f1_baseline if mark is not None else None

    def drop_f1_baseline(self, key: str) -> None:
        mark = self._marks.get(key)
        if mark is not None:
            mark.f1_baseline = None

    def pin_wake_turn(self, key: str, turn_id: str) -> None:
        mark = self._marks.get(key)
        if mark is not None and mark.f1_baseline is not None:
            mark.f1_baseline["wake_turn_id"] = turn_id

    def bump_recover_failures(self, keys: tuple[str, ...]) -> int:
        current = max(
            (
                self._marks[key].recover_failures
                for key in keys
                if key in self._marks
            ),
            default=0,
        )
        failures = current + 1
        for key in keys:
            mark = self._marks.get(key)
            if mark is not None:
                mark.recover_failures = failures
        return failures

    def forget(self, keys: tuple[str, ...]) -> None:
        for key in keys:
            self._marks.pop(key, None)

    def prune(self, now: datetime) -> None:
        cutoff = now.astimezone(timezone.utc) - timedelta(days=SENT_KEY_TTL_DAYS)
        self._marks = {
            key: mark
            for key, mark in self._marks.items()
            if (stamp := _entry_timestamp(mark)) is None or stamp >= cutoff
        }

    def to_dict(self) -> dict[str, Any]:
        return {key: mark.to_dict() for key, mark in self._marks.items()}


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
        # v1 has no `sticky` field: a nonstandard alert keeps the map it always
        # wrote on delivery, so its kind is what makes it sticky on the way back.
        sticky = kind in ("waiting_input_activity", "unknown_activity")
        return cls(
            fact_key=key if isinstance(key, str) else "",
            text=text if isinstance(text, str) else "",
            queued_at=_parse_optional(data.get("queued_at")),
            kind=kind if isinstance(kind, str) else None,
            project_id=pid if isinstance(pid, str) else None,
            sticky=sticky,
        )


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


class QuotaBook:
    """Provider waits and the failures already answered (before `quota_wait`, `ignored_failed_turns`)."""

    def __init__(
        self,
        waits: Mapping[str, QuotaWait] | None = None,
        answered: Mapping[str, list[str]] | None = None,
    ) -> None:
        self._waits: dict[str, QuotaWait] = dict(waits or {})
        self._answered: dict[str, list[str]] = {
            pid: list(ids) for pid, ids in (answered or {}).items()
        }

    def __len__(self) -> int:
        return len(self._waits)

    def __contains__(self, project_id: object) -> bool:
        return project_id in self._waits

    def is_empty(self) -> bool:
        return not self._waits

    def items(self) -> tuple[tuple[str, QuotaWait], ...]:
        return tuple(self._waits.items())

    def projects(self) -> tuple[str, ...]:
        return tuple(self._waits)

    def get(self, project_id: str) -> QuotaWait | None:
        return self._waits.get(project_id)

    def put(self, project_id: str, wait: QuotaWait) -> None:
        self._waits[project_id] = wait

    def remove(self, project_id: str) -> None:
        self._waits.pop(project_id, None)

    def answered_for(self, project_id: str) -> frozenset[str]:
        return frozenset(self._answered.get(project_id, ()))

    def set_answered(self, project_id: str, turn_ids: list[str]) -> None:
        self._answered[project_id] = list(turn_ids)

    def to_waits(self) -> dict[str, Any]:
        return {pid: wait.to_dict() for pid, wait in self._waits.items()}

    def to_answered(self) -> dict[str, list[str]]:
        return {pid: list(ids) for pid, ids in self._answered.items()}


@dataclass
class Ledger:
    """Everything `state.json` holds, through one typed surface."""

    marks: Marks = field(default_factory=Marks)
    alerts: AlertQueue = field(default_factory=AlertQueue)
    attention: Attention = field(default_factory=Attention)
    quota: QuotaBook = field(default_factory=QuotaBook)
    cuts: dict[str, dict[str, Any]] = field(default_factory=dict)
    covered_idle: dict[str, str] = field(default_factory=dict)
    notified_nonstandard: dict[str, str] = field(default_factory=dict)
    unreadable_since: dict[str, str] = field(default_factory=dict)
    source_version: int = STATE_VERSION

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
        return cls.from_dict(payload, path=path)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, path: Path | None = None) -> Ledger:
        version = data.get("version", STATE_VERSION)
        if isinstance(version, bool) or not isinstance(version, int) or version not in (1, 2):
            raise StateCorruptionError(
                path or Path("state.json"), f"unknown state version {version!r}"
            )
        sent_raw = data.get("sent_keys")
        marks = Marks(
            {
                key: Mark.from_dict(value, drop_v2_fields=version >= 2)
                for key, value in (sent_raw.items() if isinstance(sent_raw, Mapping) else ())
                if isinstance(key, str) and isinstance(value, Mapping)
            }
        )
        pending_raw = data.get("pending_david_alerts")
        alerts = AlertQueue(
            [
                QueuedAlert.from_dict(item)
                for item in (pending_raw if isinstance(pending_raw, list) else [])
                if isinstance(item, Mapping)
            ]
        )
        checks_raw = data.get("last_alert_check")
        checks = {
            pid: WakeCheck.from_dict(value)
            for pid, value in (checks_raw.items() if isinstance(checks_raw, Mapping) else ())
            if isinstance(pid, str) and isinstance(value, Mapping)
        }
        streaks_raw = data.get("unanswered_streak")
        streaks = {
            pid: value
            for pid, value in (streaks_raw.items() if isinstance(streaks_raw, Mapping) else ())
            if isinstance(pid, str)
            and isinstance(value, int)
            and not isinstance(value, bool)
        }
        waits_raw = data.get("quota_wait")
        waits: dict[str, QuotaWait] = {}
        for pid, value in (waits_raw.items() if isinstance(waits_raw, Mapping) else ()):
            if not isinstance(pid, str) or not isinstance(value, Mapping):
                continue
            wait = QuotaWait.from_dict(value)
            if wait is not None:
                waits[pid] = wait
        answered_raw = data.get("ignored_failed_turns")
        answered = {
            pid: [item for item in ids if isinstance(item, str)]
            for pid, ids in (answered_raw.items() if isinstance(answered_raw, Mapping) else ())
            if isinstance(pid, str) and isinstance(ids, list)
        }
        cuts_raw = data.get("pending_cuts")
        cuts = {
            key: dict(value)
            for key, value in (cuts_raw.items() if isinstance(cuts_raw, Mapping) else ())
            if isinstance(key, str) and isinstance(value, Mapping)
        }
        covered_raw = data.get("covered_idle")
        covered = {
            key: value
            for key, value in (covered_raw.items() if isinstance(covered_raw, Mapping) else ())
            if isinstance(key, str) and isinstance(value, str)
        }
        notified_raw = data.get("notified_nonstandard")
        notified = {
            key: value
            for key, value in (notified_raw.items() if isinstance(notified_raw, Mapping) else ())
            if isinstance(key, str) and isinstance(value, str)
        }
        unreadable_raw = data.get("unreadable_since")
        unreadable = {
            key: value
            for key, value in (unreadable_raw.items() if isinstance(unreadable_raw, Mapping) else ())
            if isinstance(key, str) and isinstance(value, str)
        }
        return cls(
            marks=marks,
            alerts=alerts,
            attention=Attention(checks, streaks),
            quota=QuotaBook(waits, answered),
            cuts=cuts,
            covered_idle=covered,
            notified_nonstandard=notified,
            unreadable_since=unreadable,
            source_version=version,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": STATE_VERSION,
            "sent_keys": self.marks.to_dict(),
            "last_alert_check": self.attention.to_checks(),
            "unanswered_streak": self.attention.to_streaks(),
            "pending_david_alerts": self.alerts.to_list(),
            "quota_wait": self.quota.to_waits(),
            "ignored_failed_turns": self.quota.to_answered(),
            "notified_nonstandard": dict(self.notified_nonstandard),
            "pending_cuts": {key: dict(value) for key, value in self.cuts.items()},
            "covered_idle": dict(self.covered_idle),
        }
        if self.unreadable_since:
            payload["unreadable_since"] = dict(self.unreadable_since)
        return payload

    def save(self, path: Path) -> None:
        atomic_write_json(path, self.to_dict())

    # -- pieces still shaped like v1 until PR5 ---------------------------------------

    def nonstandard_notified(self, key: str) -> bool:
        return key in self.notified_nonstandard

    def mark_nonstandard_notified(self, key: str, at: datetime) -> None:
        self.notified_nonstandard[key] = format_utc_timestamp(at)

    def covered_spell(self, session_id: str) -> str | None:
        return self.covered_idle.get(session_id)

    def cover_spells(self, spells: Mapping[str, str]) -> None:
        self.covered_idle.update(spells)

    def pending_cut(self, key: str) -> dict[str, Any] | None:
        entry = self.cuts.get(key)
        return dict(entry) if entry is not None else None

    def cuts_items(self) -> tuple[tuple[str, dict[str, Any]], ...]:
        return tuple((key, dict(value)) for key, value in self.cuts.items())

    def pending_cut_keys(self) -> tuple[str, ...]:
        return tuple(self.cuts)

    def remember_cut(self, key: str, entry: Mapping[str, Any]) -> None:
        self.cuts[key] = dict(entry)

    def drop_cut(self, key: str) -> None:
        self.cuts.pop(key, None)

    def unreadable_at(self, project_id: str) -> str | None:
        return self.unreadable_since.get(project_id)

    def note_unreadable(self, project_id: str, at: datetime) -> None:
        self.unreadable_since[project_id] = format_utc_timestamp(at)

    def clear_unreadable(self, project_id: str) -> None:
        self.unreadable_since.pop(project_id, None)

    def unreadable_projects(self) -> tuple[str, ...]:
        return tuple(self.unreadable_since)

    # -- one prune for the whole file ------------------------------------------------

    def prune(self, now: datetime) -> None:
        self.marks.prune(now)
        cutoff = now.astimezone(timezone.utc) - timedelta(days=SENT_KEY_TTL_DAYS)
        self.covered_idle = {
            session_id: raw
            for session_id, raw in self.covered_idle.items()
            if (parsed := _parse_optional(raw)) is not None and parsed >= cutoff
        }

    # -- one door for the David alerts -------------------------------------------------

    def record_david_alert(self, key: str, *, kind: str, at: datetime, sticky: bool = False) -> None:
        self.marks.record_david(key, kind=kind, at=at)
        if sticky:
            self.mark_nonstandard_notified(key, at)
