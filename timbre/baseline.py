"""The edge memory of the detector: F9 sessions, F2b CI and F7 cuts.

`Baseline` is what the coordinator has already been told, and `advance` is the one
rule that moves it (plan §3.5). `F1Anchor` pins the idle spell an F9 notice found;
`resolve_anchors` resolves it against a Foto without mutating anything.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from timbre import keys
from timbre.models import KINDS, CiState, Foto, format_utc_timestamp, parse_utc_timestamp

if TYPE_CHECKING:  # `marks.py` imports this module for `F1Anchor`
    from timbre.marks import Marks


def _parse_optional(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_utc_timestamp(value)
    except ValueError:
        return None


def _int_or_zero(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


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
    """An F7 cut seen but not delivered yet."""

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
        """The baseline a Foto implies, for `timbre detect --prev-foto`."""
        if foto is None:
            return cls()
        sessions = frozenset((session.project_id, session.id) for session in foto.sessions)
        unreadable_prs = foto.pr_unreadable_projects()
        pr_ci = {
            (pr.project_id, pr.number): pr.ci_state
            for pr in foto.open_prs
            if pr.state.upper() == "OPEN" and pr.project_id not in unreadable_prs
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
            if KINDS[hecho.kind].edge != "baseline_cut":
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
        frozen = pr_frozen | foto.pr_unreadable_projects()
        for key, ci in self.pr_ci.items():
            project_id, _ = key
            if project_id in frozen or project_id not in processed:
                pr_ci[key] = ci
        for pr in foto.open_prs:
            if pr.state.upper() != "OPEN":
                continue
            project_id = pr.project_id
            if project_id in frozen or project_id not in processed:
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
