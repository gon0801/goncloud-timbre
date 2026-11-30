"""The one owner of Timbre's persistent state (`state.json`).

PR5 stores `version: 2`. The delivery ledger (`Marks`, `AlertQueue`, `Attention`,
`QuotaBook`) keeps the v1 names for every piece whose shape did not change, so an
emergency rollback still reads it; the edge memory (F9 sessions, F2b CI, F7 cuts) is
a typed `Baseline`, and the F1 anchors live in one map. Loading migrates v1 in
memory and never touches disk: only the first save of a real tick copies the old
file, writes v2 and moves `last_foto.json` out of the way, in that fixed order.

`export_v1` is the way back: it writes the v1 shape the older code expects, including
a `last_foto.json` built from the baseline. A v2 file also carries the v1
`covered_idle` map, derived from `spoken_for`, so an emergency rollback to PR4 does
not recover or resend an F1 a cut already covered (plan §4.4).
"""

from __future__ import annotations

from collections.abc import Callable, Container, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
import os
from pathlib import Path
import shutil
from typing import Any, Callable, Mapping

from timbre import keys
from timbre.models import (
    SCHEMA_VERSION,
    CiState,
    Foto,
    format_utc_timestamp,
    parse_utc_timestamp,
)
from timbre.quota import QuotaBook, QuotaWait
from timbre.state import (
    StateCorruptionError,
    atomic_write_json,
    load_last_foto,
)

STATE_VERSION = 2
LEGACY_STATE_VERSION = 1
SENT_KEY_TTL_DAYS = 7

# Fields a v2 mark knows. Anything else a file carries (`nota` on Gon-PC) travels
# back in `Mark.extra` and is written unchanged.
_MARK_FIELDS = frozenset(
    {
        "status",
        "updated_at",
        "target",
        "kind",
        "client_message_id",
        "orch_id",
        "covered",
        "spoken_for",
        "recover_failures",
        "sticky",
        "anchor",
    }
)
# The v1 fields that do not survive as themselves: a pending notice's `covered_idle`
# becomes `spoken_for`, and an F9's `f1_baseline` becomes an `F1Anchor`.
_V1_MARK_FIELDS = frozenset(
    {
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
    }
)


def _parse_optional(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_utc_timestamp(value)
    except ValueError:
        return None


def _int_or_zero(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _entry_timestamp(mark: Mark) -> datetime | None:
    """The date v1 pruned by: `updated_at`, then `sent_at`, then `created_at`."""
    if mark.updated_at is not None:
        return mark.updated_at
    for name in ("sent_at", "created_at"):
        parsed = _parse_optional(mark.extra.get(name))
        if parsed is not None:
            return parsed
    return None


def _spoken_spells(mark: Mark) -> dict[str, str]:
    """The `covered_idle` map a mark's `spoken_for` stands for, as v1 wrote it."""
    spells: dict[str, str] = {}
    for fact_key in mark.spoken_for:
        parsed = keys.parse_f1(fact_key)
        if parsed is not None:
            _, session_id, spell = parsed
            spells[session_id] = spell
    return spells


# -- edge memory -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class F1Anchor:
    """The idle spell an F9 notice found, kept until the coordinator moves on.

    `idle_at` and `orch_last_at` stay text: the detector compares `idle_at` with the
    formatted session activity byte for byte, and v1 stored both as timestamps.
    `sent_at` is the moment the notice was sent (or recovered), and `wake_turn_id`
    pins the only coordinator turn the wake may have been.
    """

    project_id: str
    idle_at: str
    orch_last_at: str
    orch_id: str
    sent_at: datetime
    wake_turn_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "idle_at": self.idle_at,
            "orch_last_at": self.orch_last_at,
            "orch_id": self.orch_id,
            "sent_at": format_utc_timestamp(self.sent_at),
            "wake_turn_id": self.wake_turn_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> F1Anchor | None:
        project_id = data.get("project_id")
        idle_at = data.get("idle_at")
        orch_last_at = data.get("orch_last_at")
        orch_id = data.get("orch_id")
        sent_at = _parse_optional(data.get("sent_at"))
        if not (
            isinstance(project_id, str)
            and isinstance(idle_at, str)
            and isinstance(orch_last_at, str)
            and isinstance(orch_id, str)
            and sent_at is not None
        ):
            return None
        wake = data.get("wake_turn_id")
        return cls(
            project_id=project_id,
            idle_at=idle_at,
            orch_last_at=orch_last_at,
            orch_id=orch_id,
            sent_at=sent_at,
            wake_turn_id=wake if isinstance(wake, str) else None,
        )


@dataclass(frozen=True, slots=True)
class CutMemo:
    """An F7 cut seen but not delivered yet (before `pending_cuts[key]`)."""

    project_id: str
    session_id: str | None
    summary: str
    cut_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "session_id": self.session_id,
            "summary": self.summary,
            "cut_at": format_utc_timestamp(self.cut_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CutMemo | None:
        project_id = data.get("project_id")
        summary = data.get("summary")
        cut_at = _parse_optional(data.get("cut_at"))
        if not (isinstance(project_id, str) and isinstance(summary, str) and cut_at is not None):
            return None
        session_id = data.get("session_id")
        return cls(
            project_id=project_id,
            session_id=session_id if isinstance(session_id, str) else None,
            summary=summary,
            cut_at=cut_at,
        )


@dataclass(frozen=True, slots=True)
class Baseline:
    """What the coordinator has already been told: the edge memory of F9, F2b and F7.

    `sessions` is `(project_id, session_id)`; `None` means "never observed", so the
    first advance adopts every id that was read. `pr_ci` is the last recognised CI
    of an open PR. `cuts` holds the F7 cuts seen and not delivered yet.
    """

    sessions: frozenset[tuple[str, str]] | None = field(default=None)
    pr_ci: Mapping[tuple[str, int], CiState] = field(default_factory=dict)
    cuts: Mapping[str, CutMemo] = field(default_factory=dict)

    @classmethod
    def from_foto(cls, foto: Foto | None) -> Baseline:
        """The baseline a Foto implies, for `timbre detect --prev-foto` and migration."""
        if foto is None:
            return cls()
        sessions = frozenset((session.project_id, session.id) for session in foto.sessions)
        pr_ci = {
            (pr.project_id, pr.number): pr.ci_state
            for pr in foto.open_prs
            if pr.state.upper() == "OPEN"
        }
        return cls(sessions=sessions, pr_ci=pr_ci, cuts={})

    def known_session_ids(self) -> frozenset[str] | None:
        if self.sessions is None:
            return None
        return frozenset(session_id for _, session_id in self.sessions)

    def cut_items(self) -> tuple[tuple[str, CutMemo], ...]:
        """The remembered cuts, without exposing the map outside the ledger."""
        return tuple(self.cuts.items())

    def remember_cuts(self, hechos: Any) -> tuple[Baseline, tuple[dict[str, Any], ...]]:
        """Remember the F7 cuts of this tick; a cut already remembered is left alone."""
        cuts = dict(self.cuts)
        events: list[dict[str, Any]] = []
        for hecho in hechos:
            if hecho.kind != "F7_turn_cut":
                continue
            if hecho.fact_key in cuts:
                continue
            cut_at = hecho.event_at if hecho.event_at is not None else hecho.detected_at
            cuts[hecho.fact_key] = CutMemo(
                project_id=hecho.project_id,
                session_id=hecho.session_id,
                summary=hecho.summary,
                cut_at=cut_at,
            )
            events.append(
                {
                    "ts": format_utc_timestamp(hecho.detected_at),
                    "event": "cut_pending",
                    "project_id": hecho.project_id,
                    "kind": hecho.kind,
                    "fact_key": hecho.fact_key,
                }
            )
        if not events:
            return self, ()
        return replace(self, cuts=cuts), tuple(events)

    def advance(
        self,
        foto: Foto,
        *,
        processed: frozenset[str],
        pr_frozen: frozenset[str],
        kept_ci: frozenset[tuple[str, int]],
        delivered: Callable[[str], bool],
        cut_fresh_seconds: int,
        now: datetime,
    ) -> tuple[Baseline, tuple[dict[str, Any], ...]]:
        """Apply the one rule of §3.5 over this Foto."""
        events: list[dict[str, Any]] = []
        current = {(session.project_id, session.id) for session in foto.sessions}
        current_ids = {session_id for _, session_id in current}

        if self.sessions is None:
            # The first observation gives every id up as already known, also the ones
            # of a project this tick could not read (plan §4.3, note 7).
            sessions = frozenset(current)
        else:
            unread_projects = foto.unread_projects()
            unreadable = foto.unreadable_session_ids()
            kept_known = {
                (project_id, session_id)
                for project_id, session_id in self.sessions
                if session_id not in current_ids
                and (session_id in unreadable or project_id in unread_projects)
            }
            unannounced = {
                (session.project_id, session.id)
                for session in foto.sessions
                if session.role == "worker"
                and not session.is_terminated
                and (session.project_id, session.id) not in self.sessions
                and not delivered(keys.f9(session.project_id, session.id))
            }
            sessions = frozenset((current | kept_known) - unannounced)

        pr_ci: dict[tuple[str, int], CiState] = {}
        for key, ci in self.pr_ci.items():
            project_id, _ = key
            if project_id in pr_frozen or project_id not in processed:
                pr_ci[key] = ci
        for pr in foto.open_prs:
            if pr.state.upper() != "OPEN":
                continue
            project_id = pr.project_id
            if project_id in pr_frozen or project_id not in processed:
                continue
            key = (project_id, pr.number)
            if key in kept_ci and key in self.pr_ci:
                pr_ci[key] = self.pr_ci[key]
            else:
                pr_ci[key] = pr.ci_state

        cuts: dict[str, CutMemo] = {}
        for key, memo in self.cuts.items():
            if delivered(key):
                continue
            if (now - memo.cut_at).total_seconds() > cut_fresh_seconds:
                events.append(
                    {
                        "ts": format_utc_timestamp(now),
                        "event": "cut_expired",
                        "project_id": memo.project_id,
                        "fact_key": key,
                    }
                )
                continue
            cuts[key] = memo

        return replace(self, sessions=sessions, pr_ci=pr_ci, cuts=cuts), tuple(events)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessions": (
                None
                if self.sessions is None
                else [[pid, sid] for pid, sid in sorted(self.sessions)]
            ),
            "pr_ci": [[pid, number, ci] for (pid, number), ci in sorted(self.pr_ci.items())],
            "cuts": {key: memo.to_dict() for key, memo in self.cuts.items()},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Baseline:
        raw_sessions = data.get("sessions")
        sessions: frozenset[tuple[str, str]] | None
        if raw_sessions is None:
            sessions = None
        else:
            sessions = frozenset(
                (item[0], item[1])
                for item in (raw_sessions if isinstance(raw_sessions, list) else [])
                if isinstance(item, list)
                and len(item) == 2
                and isinstance(item[0], str)
                and isinstance(item[1], str)
            )
        raw_prs = data.get("pr_ci")
        pr_ci: dict[tuple[str, int], CiState] = {}
        for item in raw_prs if isinstance(raw_prs, list) else []:
            if not isinstance(item, list) or len(item) != 3:
                continue
            pid, number, ci = item
            if (
                isinstance(pid, str)
                and isinstance(number, int)
                and not isinstance(number, bool)
                and isinstance(ci, str)
            ):
                pr_ci[(pid, number)] = ci  # type: ignore[assignment]
        raw_cuts = data.get("cuts")
        cuts: dict[str, CutMemo] = {}
        for key, value in (raw_cuts.items() if isinstance(raw_cuts, Mapping) else ()):
            if not isinstance(key, str) or not isinstance(value, Mapping):
                continue
            memo = CutMemo.from_dict(value)
            if memo is not None:
                cuts[key] = memo
        return cls(sessions=sessions, pr_ci=pr_ci, cuts=cuts)


def resolve_anchors(
    anchors: Mapping[str, F1Anchor],
    foto: Foto,
    marks: Marks,
) -> tuple[dict[str, datetime], dict[str, F1Anchor]]:
    """Resolve the F1 anchors against this Foto, without mutating anything.

    Returns the coordinator time each worker's F1 is measured against and the anchors
    that survive: one whose coordinator was replaced, or whose wake turn was followed
    by another turn, ends here. An anchor whose F9 is not delivered yet is kept but
    unused, exactly as the v1 mark was.
    """
    baselines: dict[str, datetime] = {}
    surviving: dict[str, F1Anchor] = dict(anchors)
    workers = {
        session.id: session
        for session in foto.sessions
        if session.role == "worker"
    }
    for session_id, anchor in anchors.items():
        session = workers.get(session_id)
        if session is None:
            continue
        mark = marks.get(keys.f9(anchor.project_id, session_id))
        if mark is None or mark.status != "sent":
            continue
        if anchor.idle_at != format_utc_timestamp(session.last_activity_at):
            continue
        live = [
            other
            for other in foto.sessions
            if other.project_id == anchor.project_id
            and other.role == "orchestrator"
            and not other.is_terminated
        ]
        orch = max(live, key=lambda item: (item.updated_at, item.id)) if live else None
        if orch is not None and orch.id != mark.orch_id:
            surviving.pop(session_id, None)
        if orch is None or orch.id != mark.orch_id:
            continue
        turns_after = sorted(
            {
                (turn.started_at, turn.id)
                for turn in (
                    orch.last_turn,
                    orch.open_turn,
                    *orch.completed_turns,
                    *orch.failed_turns,
                )
                if turn is not None and turn.started_at >= anchor.sent_at
            }
        )
        wake_turn = anchor.wake_turn_id
        if turns_after and wake_turn is None:
            wake_turn = turns_after[0][1]
            surviving[session_id] = replace(anchor, wake_turn_id=wake_turn)
        if any(turn_id != wake_turn for _, turn_id in turns_after):
            surviving.pop(session_id, None)
            continue
        orch_last_at = _parse_optional(anchor.orch_last_at)
        if orch_last_at is not None:
            baselines[session_id] = orch_last_at
    return baselines, surviving


# -- delivery ledger ---------------------------------------------------------------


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
    spoken_for: tuple[str, ...] = ()
    recover_failures: int = 0
    sticky: bool = False
    anchor: F1Anchor | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """The v2 shape: an option that is empty is not written at all."""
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
        if self.spoken_for:
            payload["spoken_for"] = list(self.spoken_for)
        if self.recover_failures:
            payload["recover_failures"] = self.recover_failures
        if self.sticky:
            payload["sticky"] = True
        if self.anchor is not None:
            payload["anchor"] = self.anchor.to_dict()
        for key, value in self.extra.items():
            payload.setdefault(key, value)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Mark:
        covered_raw = data.get("covered")
        covered = (
            tuple(item for item in covered_raw if isinstance(item, str))
            if isinstance(covered_raw, list)
            else ()
        )
        spoken_raw = data.get("spoken_for")
        spoken = (
            tuple(item for item in spoken_raw if isinstance(item, str))
            if isinstance(spoken_raw, list)
            else ()
        )
        anchor_raw = data.get("anchor")
        anchor = (
            F1Anchor.from_dict(anchor_raw) if isinstance(anchor_raw, Mapping) else None
        )
        extra = {
            key: value
            for key, value in data.items()
            # `covered_idle` is the v1 compatibility mirror of `spoken_for` that a v2
            # file also carries until PR11 (see `Ledger.to_dict`): it is derived on
            # every write, never read back as if it were a field of its own.
            if key not in _MARK_FIELDS and key != "covered_idle"
        }
        return cls(
            status=data.get("status") if isinstance(data.get("status"), str) else None,
            updated_at=_parse_optional(data.get("updated_at")),
            target=data.get("target") if isinstance(data.get("target"), str) else None,
            kind=data.get("kind") if isinstance(data.get("kind"), str) else None,
            client_message_id=(
                data.get("client_message_id")
                if isinstance(data.get("client_message_id"), str)
                else None
            ),
            orch_id=data.get("orch_id") if isinstance(data.get("orch_id"), str) else None,
            covered=covered,
            spoken_for=spoken,
            recover_failures=_int_or_zero(data.get("recover_failures")),
            sticky=data.get("sticky") is True,
            anchor=anchor,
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
        """True if this key was sent, directly or as the F1 a delivered cut spoke for."""
        mark = self._marks.get(key)
        if mark is not None and mark.extra.get("legacy_covered_idle"):
            # The v1 top-level `covered_idle` said this spell was already covered,
            # even when its own mark was still pending_send.
            return True
        if mark is not None and mark.status == "sent":
            return True
        return any(
            other.status == "sent" and key in other.spoken_for
            for other in self._marks.values()
        )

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
        if mark is None:
            return {}
        spell: dict[str, str] = {}
        for fact_key in mark.spoken_for:
            parsed = keys.parse_f1(fact_key)
            if parsed is not None:
                _, session_id, idle_at = parsed
                spell[session_id] = idle_at
        return spell

    def sticky(self, key: str) -> bool:
        mark = self._marks.get(key)
        return mark is not None and mark.sticky

    def begin(
        self,
        keys_: tuple[str, ...],
        *,
        cid: str,
        orch_id: str,
        at: datetime,
        covered: tuple[str, ...],
        spoken_for: tuple[str, ...],
        anchors: Mapping[str, F1Anchor],
    ) -> None:
        for key in keys_:
            self._marks[key] = Mark(
                status="pending_send",
                updated_at=at,
                client_message_id=cid,
                orch_id=orch_id,
                covered=covered,
                spoken_for=spoken_for,
                anchor=anchors.get(key),
            )

    def confirm(self, keys_: tuple[str, ...], *, cid: str, orch_id: str, at: datetime) -> None:
        for key in keys_:
            prior = self._marks.get(key)
            self._marks[key] = Mark(
                status="sent",
                updated_at=at,
                client_message_id=cid,
                orch_id=orch_id,
                spoken_for=prior.spoken_for if prior is not None else (),
                sticky=prior.sticky if prior is not None else False,
                anchor=prior.anchor if prior is not None else None,
            )

    def record_david(self, key: str, *, kind: str, at: datetime, sticky: bool = False) -> None:
        self._marks[key] = Mark(
            status="sent",
            updated_at=at,
            target="david",
            kind=kind,
            sticky=sticky,
        )

    def bump_recover_failures(self, keys_: tuple[str, ...]) -> int:
        current = max(
            (self._marks[key].recover_failures for key in keys_ if key in self._marks),
            default=0,
        )
        failures = current + 1
        for key in keys_:
            mark = self._marks.get(key)
            if mark is not None:
                mark.recover_failures = failures
        return failures

    def forget(self, keys_: tuple[str, ...]) -> None:
        for key in keys_:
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


# -- migration v1 -> v2 ------------------------------------------------------------


def _migrate_mark(
    key: str,
    raw: Mapping[str, Any],
    pid_for_sid: Mapping[str, str],
) -> tuple[Mark, F1Anchor | None]:
    """One v1 `sent_keys` entry as the v2 mark, plus its F1 anchor if it carries one."""
    status = raw.get("status") if isinstance(raw.get("status"), str) else None
    updated_at = _parse_optional(raw.get("updated_at"))
    target = raw.get("target") if isinstance(raw.get("target"), str) else None
    kind = raw.get("kind") if isinstance(raw.get("kind"), str) else None
    cid = raw.get("client_message_id")
    orch_id = raw.get("orch_id") if isinstance(raw.get("orch_id"), str) else None
    covered_raw = raw.get("covered")
    covered = (
        tuple(item for item in covered_raw if isinstance(item, str))
        if isinstance(covered_raw, list)
        else ()
    )
    spoken: list[str] = []
    covered_idle = raw.get("covered_idle")
    if isinstance(covered_idle, Mapping):
        for session_id, spell in covered_idle.items():
            project_id = pid_for_sid.get(str(session_id))
            if project_id is not None and isinstance(spell, str):
                spoken.append(keys.f1(project_id, str(session_id), spell))
    anchor: F1Anchor | None = None
    baseline_raw = raw.get("f1_baseline")
    parsed = keys.parse_f9(key)
    if (
        isinstance(baseline_raw, Mapping)
        and parsed is not None
        and updated_at is not None
        and isinstance(baseline_raw.get("idle_at"), str)
        and isinstance(baseline_raw.get("orch_last_at"), str)
    ):
        wake = baseline_raw.get("wake_turn_id")
        anchor = F1Anchor(
            project_id=parsed[0],
            idle_at=str(baseline_raw["idle_at"]),
            orch_last_at=str(baseline_raw["orch_last_at"]),
            orch_id=orch_id or "",
            sent_at=updated_at,
            wake_turn_id=wake if isinstance(wake, str) else None,
        )
    extra = {name: value for name, value in raw.items() if name not in _V1_MARK_FIELDS}
    mark = Mark(
        status=status,
        updated_at=updated_at,
        target=target,
        kind=kind,
        client_message_id=cid if isinstance(cid, str) else None,
        orch_id=orch_id,
        covered=covered,
        spoken_for=tuple(spoken),
        recover_failures=_int_or_zero(raw.get("recover_failures")),
        anchor=anchor if status != "sent" else None,
        extra=extra,
    )
    return mark, anchor


def _raw_map(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = data.get(name)
    return value if isinstance(value, Mapping) else {}


def _raw_list(data: Mapping[str, Any], name: str) -> list[Any]:
    value = data.get(name)
    return value if isinstance(value, list) else []


def _pid_map_from_keys(keys: Any) -> dict[str, str]:
    """A session -> project map inferred from fact keys that carry both ids."""
    found: dict[str, str] = {}
    for key in keys:
        if not isinstance(key, str):
            continue
        parts = key.split(":")
        if len(parts) >= 3 and parts[0] in ("f1", "f6", "f7", "f8", "f9"):
            project_id, session_id = parts[1], parts[2]
            if project_id and session_id:
                found.setdefault(session_id, project_id)
    return found


def migrate_v1(state: Mapping[str, Any], last_foto: Foto | None) -> Ledger:
    """The pure v1 -> v2 migration of plan §4.3."""
    baseline = Baseline.from_foto(last_foto)
    # `last_foto` is the plan's source, but it can be missing or damaged exactly at
    # the migration. The fact keys still name the project of their session, so both
    # the top-level map and a pending mark's `covered_idle` keep their project.
    pid_for_sid = {
        session_id: project_id for project_id, session_id in (baseline.sessions or ())
    }
    for session_id, project_id in _pid_map_from_keys(
        _raw_map(state, "sent_keys")
    ).items():
        pid_for_sid.setdefault(session_id, project_id)
    marks: dict[str, Mark] = {}
    anchors: dict[str, F1Anchor] = {}
    for key, raw in _raw_map(state, "sent_keys").items():
        if not isinstance(key, str) or not isinstance(raw, Mapping):
            continue
        mark, anchor = _migrate_mark(key, raw, pid_for_sid)
        marks[key] = mark
        if anchor is not None:
            parsed = keys.parse_f9(key)
            if parsed is None:
                continue
            if mark.status == "sent":
                anchors[parsed[1]] = anchor
            else:
                mark.anchor = anchor

    # A v1 top-level `covered_idle` is a delivered F1 for that spell.
    for session_id, spell in _raw_map(state, "covered_idle").items():
        project_id = pid_for_sid.get(str(session_id))
        if project_id is None or not isinstance(spell, str):
            continue
        fact_key = keys.f1(project_id, str(session_id), spell)
        existing = marks.get(fact_key)
        if existing is None:
            marks[fact_key] = Mark(
                status="sent",
                updated_at=_parse_optional(spell),
                target="orchestrator",
                extra={"legacy_covered_idle": True},
            )
        elif existing.status != "sent":
            # v1 suppressed this F1 through the top-level map before looking at its
            # pending_send mark; the mark stays, but it must not be recovered or
            # re-sent after the migration, and the export keeps the map.
            existing.extra["legacy_covered_idle"] = True

    notified = {
        key: value
        for key, value in _raw_map(state, "notified_nonstandard").items()
        if isinstance(key, str) and isinstance(value, str)
    }
    for key, stamp in notified.items():
        if key in marks:
            marks[key].sticky = True
        else:
            marks[key] = Mark(
                status="sent",
                updated_at=_parse_optional(stamp),
                target="david",
                sticky=True,
                extra={"legacy_nonstandard": True},
            )

    cuts: dict[str, CutMemo] = {}
    for key, raw in _raw_map(state, "pending_cuts").items():
        if not isinstance(key, str) or not isinstance(raw, Mapping):
            continue
        known = marks.get(key)
        if known is not None and known.status == "sent":
            # The cut was delivered: the next tick would drop it, so it is not an
            # undelivered memo to replay.
            continue
        raw_cut = raw.get("cut_at", raw.get("detected_at"))
        cut_at = _parse_optional(raw_cut)
        project_id = raw.get("project_id")
        summary = raw.get("summary")
        if not (isinstance(project_id, str) and isinstance(summary, str) and cut_at is not None):
            continue
        session_id = raw.get("session_id")
        cuts[key] = CutMemo(
            project_id=project_id,
            session_id=session_id if isinstance(session_id, str) else None,
            summary=summary,
            cut_at=cut_at,
        )

    baseline = replace(baseline, cuts=cuts)

    alerts = AlertQueue(
        [
            QueuedAlert.from_dict(item)
            for item in _raw_list(state, "pending_david_alerts")
            if isinstance(item, Mapping)
        ]
    )
    checks = {
        pid: WakeCheck.from_dict(value)
        for pid, value in _raw_map(state, "last_alert_check").items()
        if isinstance(pid, str) and isinstance(value, Mapping)
    }
    streaks = {
        pid: value
        for pid, value in _raw_map(state, "unanswered_streak").items()
        if isinstance(pid, str) and isinstance(value, int) and not isinstance(value, bool)
    }
    waits: dict[str, QuotaWait] = {}
    for pid, value in _raw_map(state, "quota_wait").items():
        if not isinstance(pid, str) or not isinstance(value, Mapping):
            continue
        wait = QuotaWait.from_dict(value)
        if wait is not None:
            waits[pid] = wait
    answered = {
        pid: [item for item in ids if isinstance(item, str)]
        for pid, ids in _raw_map(state, "ignored_failed_turns").items()
        if isinstance(pid, str) and isinstance(ids, list)
    }
    unreadable = {
        key: value
        for key, value in _raw_map(state, "unreadable_since").items()
        if isinstance(key, str) and isinstance(value, str)
    }
    return Ledger(
        marks=Marks(marks),
        alerts=alerts,
        attention=Attention(checks, streaks),
        quota=QuotaBook(waits, answered),
        baseline=baseline,
        f1_anchors=anchors,
        unreadable_since=unreadable,
        notified_nonstandard=notified,
        source_version=LEGACY_STATE_VERSION,
    )


# -- the ledger --------------------------------------------------------------------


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
    # Kept and written until PR11 only so a rollback does not resend a nonstandard
    # alert; the source of truth is `Mark.sticky`.
    notified_nonstandard: dict[str, str] = field(default_factory=dict)
    source_version: int = STATE_VERSION
    # Migration bookkeeping, never persisted.
    needs_v1_backup: bool = False
    legacy_last_foto: bool = False
    remigrated_v1: bool = False
    remigrated_fingerprint: str | None = None
    event_sink: Callable[[dict[str, Any]], None] | None = None
    _migration_stamp: str | None = None

    # -- load / save -----------------------------------------------------------------

    @classmethod
    def load(cls, path: Path) -> Ledger:
        last_foto_path = path.with_name("last_foto.json")
        if not path.is_file():
            # No state: the Foto is the only baseline there is.
            last_foto = load_last_foto(last_foto_path)
            ledger = cls()
            ledger.source_version = STATE_VERSION
            ledger.legacy_last_foto = last_foto_path.is_file()
            if last_foto is not None:
                ledger.baseline = Baseline.from_foto(last_foto)
            return ledger
        try:
            payload = json.loads(path.read_text(encoding="utf-8").lstrip("\ufeff"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise StateCorruptionError(path, str(exc)) from exc
        if not isinstance(payload, Mapping):
            raise StateCorruptionError(
                path, f"expected JSON object, got {type(payload).__name__}"
            )
        version = payload.get("version", LEGACY_STATE_VERSION)
        if isinstance(version, bool) or not isinstance(version, int) or version not in (1, 2):
            raise StateCorruptionError(path, f"unknown state version {version!r}")
        if version == LEGACY_STATE_VERSION:
            ledger = migrate_v1(payload, load_last_foto(last_foto_path))
        else:
            # A v2 file already has its baseline: never read the old Foto, only
            # remember that it is there so a real save can move it.
            ledger = cls.from_dict(payload)
        ledger.source_version = version
        ledger.needs_v1_backup = version == LEGACY_STATE_VERSION
        ledger.legacy_last_foto = last_foto_path.is_file()
        backups = path.parent / "respaldos"
        if version == LEGACY_STATE_VERSION:
            ledger.remigrated_v1 = any(backups.glob("last_foto.v1.*.json"))
            if ledger.remigrated_v1:
                ledger.remigrated_fingerprint = _file_fingerprint(path)
        return ledger

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, path: Path | None = None) -> Ledger:
        version = data.get("version", STATE_VERSION)
        if isinstance(version, bool) or not isinstance(version, int) or version not in (1, 2):
            raise StateCorruptionError(
                path or Path("state.json"), f"unknown state version {version!r}"
            )
        if version == LEGACY_STATE_VERSION:
            return migrate_v1(data, None)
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
        raw_baseline = data.get("baseline")
        baseline = (
            Baseline.from_dict(raw_baseline)
            if isinstance(raw_baseline, Mapping)
            else Baseline()
        )
        anchors: dict[str, F1Anchor] = {}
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
        notified = {
            key: value
            for key, value in _raw_map(data, "notified_nonstandard").items()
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
            notified_nonstandard=notified,
            source_version=STATE_VERSION,
        )

    def to_dict(self) -> dict[str, Any]:
        sent: dict[str, Any] = self.marks.to_dict()
        # Compatibility until PR11, like `notified_nonstandard`: an emergency rollback
        # without `export-v1` lands on PR4's loader, which decides coverage from
        # `covered_idle` and drops `spoken_for` (plan §4.4). So a pending cut also
        # writes the spells it speaks for on its own mark, and the top-level map
        # carries every coverage v2 already counts as delivered.
        for key, mark in self.marks.items():
            if mark.status != "pending_send":
                continue
            spells = _spoken_spells(mark)
            if spells:
                sent[key]["covered_idle"] = spells
        payload: dict[str, Any] = {
            "version": STATE_VERSION,
            "sent_keys": sent,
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
            "notified_nonstandard": dict(self.notified_nonstandard),
        }
        covered_spells = self._v1_covered_idle()
        if covered_spells:
            payload["covered_idle"] = covered_spells
        if self.unreadable_since:
            payload["unreadable_since"] = dict(self.unreadable_since)
        return payload

    def save(self, path: Path) -> None:
        """Write v2. On the first save after a v1 load, the fixed order of §4.3 runs."""
        if self.needs_v1_backup and path.is_file():
            self._backup_v1(path)
        atomic_write_json(path, self.to_dict())
        self.needs_v1_backup = False
        self.source_version = STATE_VERSION
        if self.legacy_last_foto:
            self._move_last_foto(path)

    def _stamp(self) -> str:
        if self._migration_stamp is None:
            self._migration_stamp = datetime.now(timezone.utc).strftime(
                "%Y%m%dT%H%M%S%fZ"
            )
        return self._migration_stamp

    def _backup_v1(self, path: Path) -> None:
        backups = path.parent / "respaldos"
        if any(backups.glob("state.v1.*.json")):
            return
        backups.mkdir(parents=True, exist_ok=True)
        target = backups / f"state.v1.{self._stamp()}.json"
        if target.exists():
            return
        shutil.copy2(path, target)

    def _move_last_foto(self, path: Path) -> None:
        source = path.with_name("last_foto.json")
        if not source.is_file():
            self.legacy_last_foto = False
            return
        backups = path.parent / "respaldos"
        target = backups / f"last_foto.v1.{self._stamp()}.json"
        try:
            backups.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
        except OSError as exc:
            self._emit(
                {
                    "event": "last_foto_move_failed",
                    "detail": str(exc),
                }
            )
            return
        self.legacy_last_foto = False
        self._emit({"event": "last_foto_moved", "path": str(target)})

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
        # `notified_nonstandard` is still written until PR11, so an old sticky mark
        # that the 7-day prune removed still keeps the alert quiet, as v1 did.
        return self.marks.sticky(key) or key in self.notified_nonstandard

    def mark_nonstandard_notified(self, key: str, at: datetime) -> None:
        self.notified_nonstandard[key] = format_utc_timestamp(at)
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
            self.notified_nonstandard[key] = format_utc_timestamp(at)

    # -- export v2 -> v1 -------------------------------------------------------------

    def export_v1(self) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """The v1 file the previous code reads, plus a `last_foto.json` from the baseline."""
        sent: dict[str, Any] = {}
        for key, mark in self.marks.items():
            if mark.extra.get("legacy_nonstandard"):
                # The map `notified_nonstandard` is the v1 shape; the mark is only
                # the v2 source of truth.
                continue
            if mark.extra.get("legacy_covered_idle") and mark.status == "sent":
                # The synthetic mark of a top-level `covered_idle` goes back to the
                # map, not into `sent_keys`. An existing pending F1 mark stays.
                continue
            sent[key] = self._v1_mark(key, mark)
        state: dict[str, Any] = {
            "version": LEGACY_STATE_VERSION,
            "sent_keys": sent,
            "last_alert_check": self.attention.to_checks(),
            "unanswered_streak": self.attention.to_streaks(),
            "pending_david_alerts": self.alerts.to_list(),
            "quota_wait": self.quota.to_waits(),
            "ignored_failed_turns": self.quota.to_answered(),
            "notified_nonstandard": self._v1_notified_nonstandard(),
            "pending_cuts": {
                key: memo.to_dict() for key, memo in self.baseline.cut_items()
            },
            "covered_idle": self._v1_covered_idle(),
        }
        if self.unreadable_since:
            state["unreadable_since"] = dict(self.unreadable_since)
        return state, self._v1_last_foto()

    def _v1_notified_nonstandard(self) -> dict[str, str]:
        notified = dict(self.notified_nonstandard)
        for key, mark in self.marks.items():
            if mark.sticky and key not in notified:
                notified[key] = (
                    format_utc_timestamp(mark.updated_at)
                    if mark.updated_at is not None
                    else ""
                )
        return notified

    def _v1_mark(self, key: str, mark: Mark) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if mark.status is not None:
            payload["status"] = mark.status
        if mark.updated_at is not None:
            payload["updated_at"] = format_utc_timestamp(mark.updated_at)
        if mark.target is not None:
            payload["target"] = mark.target
        if mark.kind is not None:
            payload["kind"] = mark.kind
        if mark.client_message_id is not None:
            payload["client_message_id"] = mark.client_message_id
        if mark.orch_id is not None:
            payload["orch_id"] = mark.orch_id
        if mark.covered:
            payload["covered"] = list(mark.covered)
        covered_idle = _spoken_spells(mark)
        if covered_idle or mark.status == "pending_send":
            payload["covered_idle"] = covered_idle
        anchor = mark.anchor
        if anchor is None:
            parsed_f9 = keys.parse_f9(key)
            if parsed_f9 is not None:
                anchor = self.f1_anchors.get(parsed_f9[1])
        if anchor is not None:
            baseline: dict[str, Any] = {
                "idle_at": anchor.idle_at,
                "orch_last_at": anchor.orch_last_at,
            }
            if anchor.wake_turn_id is not None:
                baseline["wake_turn_id"] = anchor.wake_turn_id
            payload["f1_baseline"] = baseline
        if mark.recover_failures:
            payload["recover_failures"] = mark.recover_failures
        for extra_key, value in mark.extra.items():
            if extra_key in ("legacy_covered_idle", "legacy_nonstandard"):
                continue
            payload.setdefault(extra_key, value)
        return payload

    def _v1_covered_idle(self) -> dict[str, str]:
        covered: dict[str, tuple[datetime | None, str]] = {}
        for key, mark in self.marks.items():
            spells: list[tuple[str, str]] = []
            if mark.extra.get("legacy_covered_idle"):
                parsed = keys.parse_f1(key)
                if parsed is not None:
                    spells.append((parsed[1], parsed[2]))
            if mark.status == "sent" and mark.spoken_for:
                for fact_key in mark.spoken_for:
                    other = keys.parse_f1(fact_key)
                    if other is not None:
                        spells.append((other[1], other[2]))
            for session_id, spell in spells:
                stamp = _parse_optional(spell)
                prior = covered.get(session_id)
                if prior is None or (stamp is not None and (prior[0] is None or stamp >= prior[0])):
                    covered[session_id] = (stamp, spell)
        return {session_id: spell for session_id, (_, spell) in covered.items()}

    def _v1_last_foto(self) -> dict[str, Any] | None:
        if self.baseline.sessions is None and not self.baseline.pr_ci:
            return None
        # A stable timestamp: export_v1 has no clock of its own, and two exports of the
        # same ledger must be the same file (the old code only reads ids and CI states).
        stamps = [mark.updated_at for _, mark in self.marks.items() if mark.updated_at]
        now = max(stamps) if stamps else datetime(1970, 1, 1, tzinfo=timezone.utc)
        stamp = format_utc_timestamp(now)
        sessions = [
            {
                "id": session_id,
                "project_id": project_id,
                "role": "worker",
                "status": "unknown",
                "activity": "unknown",
                "is_terminated": False,
                "last_activity_at": stamp,
                "updated_at": stamp,
                "pr_numbers": [],
                "last_turn": None,
                "activity_detail": None,
                "progress": None,
                "open_turn": None,
                "failed_turns": [],
                "completed_turns": [],
                "progress_readable": True,
                "progress_covers_turn": True,
            }
            for project_id, session_id in sorted(self.baseline.sessions or ())
        ]
        open_prs = [
            {
                "project_id": project_id,
                "number": number,
                "state": "OPEN",
                "head_sha": "",
                "ci_state": ci,
                "updated_at": stamp,
            }
            for (project_id, number), ci in sorted(self.baseline.pr_ci.items())
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "machine": "export-v1",
            "ao_version": "",
            "captured_at": stamp,
            "projects": [],
            "sessions": sessions,
            "reviews": [],
            "open_prs": open_prs,
            "gh_errors": [],
            "failed_gh_repos": [],
            "pending_reports": [],
            "reports_error": None,
            "gaps": [],
        }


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
