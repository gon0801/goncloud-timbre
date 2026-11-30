"""Typed domain models and Foto serialization for goncloud-timbre."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import re
from types import MappingProxyType
from typing import Any, Literal, cast, get_args

SCHEMA_VERSION = 1

# Every coordinator notice starts with this prefix, and none is longer than the cap:
# `guard` refuses an `ao send` that breaks either. This is their only source.
NOTICE_PREFIX = "[TIMBRE] "
MAX_NOTICE_LEN = 400

# A checkpoint says "still going", not "read this now". Every other state, including
# one AO adds later, is a report the coordinator has to see.
QUIET_REPORT_STATES: frozenset[str] = frozenset({"checkpoint"})

SessionRole = Literal["orchestrator", "worker"]
ActivityState = Literal["active", "idle", "exited", "waiting_input", "unknown"]
TurnState = Literal["completed", "failed", "running", "queued", "recovered"]
CiState = Literal["passing", "failing", "pending", "unknown", "none"]
ReviewStatus = Literal[
    "complete", "running", "pending", "cancelled", "failed", "ineligible", "unknown"
]
FactKind = Literal[
    "F1_worker_idle",
    "F2_pr_approved",
    "F2_ci_done",
    "F3_review_cancelled",
    "F3_review_stalled",
    "F4_orch_terminated",
    "F5_stalled_2h",
    "F6_worker_hung",
    "F7_turn_cut",
    "F8_worker_report",
    "F9_worker_new",
    "Q_quota_back",
]
FactTarget = Literal["orchestrator", "david"]

VALID_SESSION_ROLES: frozenset[str] = frozenset(get_args(SessionRole))
VALID_ACTIVITY_STATES: frozenset[str] = frozenset(get_args(ActivityState))
RAW_ACTIVITY_STATES: frozenset[str] = VALID_ACTIVITY_STATES - {"unknown"}
VALID_TURN_STATES: frozenset[str] = frozenset(get_args(TurnState))
VALID_CI_STATES: frozenset[str] = frozenset(get_args(CiState))
VALID_REVIEW_STATUSES: frozenset[str] = frozenset(get_args(ReviewStatus))
VALID_FACT_KINDS: frozenset[str] = frozenset(get_args(FactKind))
VALID_FACT_TARGETS: frozenset[str] = frozenset(get_args(FactTarget))

# AO 0.15.7 emits "completed" on review runs where 0.15.3 emitted "complete".
_REVIEW_STATUS_ALIASES: Mapping[str, ReviewStatus] = {"completed": "complete"}


def normalize_review_status(raw: str) -> ReviewStatus:
    """Map an AO review run status into Timbre's vocabulary without aborting the tick."""
    normalized = _REVIEW_STATUS_ALIASES.get(raw, raw)
    if normalized in VALID_REVIEW_STATUSES:
        return cast(ReviewStatus, normalized)
    return "unknown"

_RFC3339_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$"
)


def parse_utc_timestamp(raw: str) -> datetime:
    """Parse an RFC3339 timestamp with 0-9 fractional digits into UTC datetime."""
    if not isinstance(raw, str):
        raise ValueError(f"expected RFC3339 string, got {type(raw).__name__}")
    match = _RFC3339_RE.match(raw.strip())
    if not match:
        raise ValueError(f"invalid RFC3339 timestamp: {raw!r}")
    date_part, time_part, frac_part, tz_part = match.groups()
    if frac_part is not None:
        microseconds = frac_part[:6].ljust(6, "0")
        iso = f"{date_part}T{time_part}.{microseconds}"
    else:
        iso = f"{date_part}T{time_part}"
    iso += "+00:00" if tz_part == "Z" else tz_part
    return datetime.fromisoformat(iso).astimezone(timezone.utc)


def format_utc_timestamp(dt: datetime) -> str:
    """Format a timezone-aware datetime as ISO-8601 UTC ending with 'Z'."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.isoformat().replace("+00:00", "Z")


def notice_head(kind_label: str, project_id: str) -> str:
    """What every coordinator notice carries before its body."""
    return f"{NOTICE_PREFIX}{kind_label} ({project_id}): "


def fit_body(
    kind_label: str,
    project_id: str,
    head: str,
    flexible: str,
    tail: str,
    *,
    min_room: int = 0,
    fallback: str = "",
) -> str:
    """Build a body whose fixed parts survive the cap: only `flexible` shrinks.

    The room is what the notice head, `head` and `tail` leave under the cap. Below
    `min_room`, or when nothing of `flexible` fits, `fallback` stands in for it.
    """
    room = MAX_NOTICE_LEN - len(notice_head(kind_label, project_id)) - len(head) - len(tail)
    if room < min_room:
        viewed = fallback
    else:
        viewed = flexible[: max(room, 0)] or fallback
    return f"{head}{viewed}{tail}"


def _require_str(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"field {key!r} must be str")
    return value


def _require_int(data: Mapping[str, Any], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"field {key!r} must be int")
    return value


def _require_bool(data: Mapping[str, Any], key: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"field {key!r} must be bool")
    return value


def _require_literal(data: Mapping[str, Any], key: str, allowed: frozenset[str]) -> Any:
    value = _require_str(data, key)
    if value not in allowed:
        raise ValueError(f"field {key!r} has unexpected value {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class ProjectInfo:
    id: str
    github_repo: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "github_repo": self.github_repo,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProjectInfo:
        repo = data.get("github_repo")
        if repo is not None and not isinstance(repo, str):
            raise ValueError("field 'github_repo' must be str or None")
        return cls(
            id=_require_str(data, "id"),
            github_repo=repo,
        )


@dataclass(frozen=True, slots=True)
class TurnSnapshot:
    """A turn of a session, as reported by the public AO CLI."""

    id: str
    state: TurnState
    started_at: datetime
    completed_at: datetime | None
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "started_at": format_utc_timestamp(self.started_at),
            "completed_at": (
                format_utc_timestamp(self.completed_at) if self.completed_at else None
            ),
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TurnSnapshot:
        completed_raw = data.get("completed_at")
        if completed_raw is not None and not isinstance(completed_raw, str):
            raise ValueError("field 'completed_at' must be str or None")
        error = data.get("error")
        if error is not None and not isinstance(error, str):
            raise ValueError("field 'error' must be str or None")
        return cls(
            id=_require_str(data, "id"),
            state=_require_literal(data, "state", VALID_TURN_STATES),
            started_at=parse_utc_timestamp(_require_str(data, "started_at")),
            completed_at=(
                parse_utc_timestamp(completed_raw) if isinstance(completed_raw, str) else None
            ),
            error=error,
        )


@dataclass(frozen=True, slots=True)
class ProgressSnapshot:
    """Newest durable transcript entry: the only sign that a session is moving.

    AO's `activity` flag says what the harness believes, not whether output kept
    coming. A session can sit at `active` for an hour with no new entry.
    """

    last_entry_at: datetime
    last_step: str
    turn_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_entry_at": format_utc_timestamp(self.last_entry_at),
            "last_step": self.last_step,
            "turn_id": self.turn_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProgressSnapshot:
        turn_id = data.get("turn_id")
        if turn_id is not None and not isinstance(turn_id, str):
            raise ValueError("field 'turn_id' must be str or None")
        return cls(
            last_entry_at=parse_utc_timestamp(_require_str(data, "last_entry_at")),
            last_step=_require_str(data, "last_step"),
            turn_id=turn_id,
        )


@dataclass(frozen=True, slots=True)
class PendingReport:
    """A report AO stored for a session and never handed to the orchestrator.

    `ao report` writes a row, and every turn the timbre's own `ao send` creates
    carries `origin=automation`. Measured 2026-11-24: three `needs_input` reports
    for `goncloud-orbit-40` sat at `delivery_state=pending` with zero delivery
    attempts, and the coordinator never received them. The row is the only trace of
    a worker asking for attention outside its turn; `created_at` is what says the
    coordinator has not had a turn since.
    """

    id: str
    session_id: str
    project_id: str
    state: str
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            "state": self.state,
            "created_at": format_utc_timestamp(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PendingReport:
        return cls(
            id=_require_str(data, "id"),
            session_id=_require_str(data, "session_id"),
            project_id=_require_str(data, "project_id"),
            state=_require_str(data, "state"),
            created_at=parse_utc_timestamp(_require_str(data, "created_at")),
        )


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    id: str
    project_id: str
    role: SessionRole
    status: str
    activity: ActivityState
    is_terminated: bool
    last_activity_at: datetime
    updated_at: datetime
    pr_numbers: tuple[int, ...]
    last_turn: TurnSnapshot | None = None
    activity_detail: str | None = None
    progress: ProgressSnapshot | None = None
    open_turn: TurnSnapshot | None = None
    failed_turns: tuple[TurnSnapshot, ...] = ()
    progress_readable: bool = True
    progress_covers_turn: bool = True
    completed_turns: tuple[TurnSnapshot, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "project_id": self.project_id,
            "role": self.role,
            "status": self.status,
            "activity": self.activity,
            "is_terminated": self.is_terminated,
            "last_activity_at": format_utc_timestamp(self.last_activity_at),
            "updated_at": format_utc_timestamp(self.updated_at),
            "pr_numbers": list(self.pr_numbers),
            "last_turn": self.last_turn.to_dict() if self.last_turn is not None else None,
            "activity_detail": self.activity_detail,
            "progress": self.progress.to_dict() if self.progress is not None else None,
            "open_turn": self.open_turn.to_dict() if self.open_turn is not None else None,
            "failed_turns": [turn.to_dict() for turn in self.failed_turns],
            "completed_turns": [turn.to_dict() for turn in self.completed_turns],
            "progress_readable": self.progress_readable,
            "progress_covers_turn": self.progress_covers_turn,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionSnapshot:
        raw_prs = data.get("pr_numbers")
        if not isinstance(raw_prs, list) or any(
            isinstance(n, bool) or not isinstance(n, int) for n in raw_prs
        ):
            raise ValueError("field 'pr_numbers' must be a list of ints")
        raw_turn = data.get("last_turn")
        if raw_turn is not None and not isinstance(raw_turn, Mapping):
            raise ValueError("field 'last_turn' must be an object or null")
        raw_detail = data.get("activity_detail")
        if raw_detail is not None and not isinstance(raw_detail, str):
            raise ValueError("field 'activity_detail' must be str or null")
        raw_progress = data.get("progress")
        if raw_progress is not None and not isinstance(raw_progress, Mapping):
            raise ValueError("field 'progress' must be an object or null")
        raw_open_turn = data.get("open_turn")
        if raw_open_turn is not None and not isinstance(raw_open_turn, Mapping):
            raise ValueError("field 'open_turn' must be an object or null")
        raw_failed = data.get("failed_turns", [])
        if not isinstance(raw_failed, list):
            raise ValueError("field 'failed_turns' must be a list")
        raw_completed = data.get("completed_turns", [])
        if not isinstance(raw_completed, list):
            raise ValueError("field 'completed_turns' must be a list")
        raw_readable = data.get("progress_readable", True)
        if not isinstance(raw_readable, bool):
            raise ValueError("field 'progress_readable' must be bool")
        raw_covers = data.get("progress_covers_turn", True)
        if not isinstance(raw_covers, bool):
            raise ValueError("field 'progress_covers_turn' must be bool")
        return cls(
            id=_require_str(data, "id"),
            project_id=_require_str(data, "project_id"),
            role=_require_literal(data, "role", VALID_SESSION_ROLES),
            status=_require_str(data, "status"),
            activity=_require_literal(data, "activity", VALID_ACTIVITY_STATES),
            is_terminated=_require_bool(data, "is_terminated"),
            last_activity_at=parse_utc_timestamp(_require_str(data, "last_activity_at")),
            updated_at=parse_utc_timestamp(_require_str(data, "updated_at")),
            pr_numbers=tuple(raw_prs),
            last_turn=(
                TurnSnapshot.from_dict(raw_turn) if isinstance(raw_turn, Mapping) else None
            ),
            activity_detail=raw_detail,
            progress=(
                ProgressSnapshot.from_dict(raw_progress)
                if isinstance(raw_progress, Mapping)
                else None
            ),
            open_turn=(
                TurnSnapshot.from_dict(raw_open_turn)
                if isinstance(raw_open_turn, Mapping)
                else None
            ),
            failed_turns=tuple(TurnSnapshot.from_dict(turn) for turn in raw_failed),
            completed_turns=tuple(TurnSnapshot.from_dict(turn) for turn in raw_completed),
            progress_readable=raw_readable,
            progress_covers_turn=raw_covers,
        )


@dataclass(frozen=True, slots=True)
class ReviewSnapshot:
    session_id: str
    project_id: str
    pr_number: int
    target_sha: str
    run_id: str
    status: ReviewStatus
    verdict: str
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "project_id": self.project_id,
            "pr_number": self.pr_number,
            "target_sha": self.target_sha,
            "run_id": self.run_id,
            "status": self.status,
            "verdict": self.verdict,
            "created_at": format_utc_timestamp(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReviewSnapshot:
        return cls(
            session_id=_require_str(data, "session_id"),
            project_id=_require_str(data, "project_id"),
            pr_number=_require_int(data, "pr_number"),
            target_sha=_require_str(data, "target_sha"),
            run_id=_require_str(data, "run_id"),
            status=_require_literal(data, "status", VALID_REVIEW_STATUSES),
            verdict=_require_str(data, "verdict"),
            created_at=parse_utc_timestamp(_require_str(data, "created_at")),
        )


@dataclass(frozen=True, slots=True)
class PrSnapshot:
    project_id: str
    number: int
    state: str
    head_sha: str
    ci_state: CiState
    updated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "number": self.number,
            "state": self.state,
            "head_sha": self.head_sha,
            "ci_state": self.ci_state,
            "updated_at": format_utc_timestamp(self.updated_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PrSnapshot:
        return cls(
            project_id=_require_str(data, "project_id"),
            number=_require_int(data, "number"),
            state=_require_str(data, "state"),
            head_sha=_require_str(data, "head_sha"),
            ci_state=_require_literal(data, "ci_state", VALID_CI_STATES),
            updated_at=parse_utc_timestamp(_require_str(data, "updated_at")),
        )


class GapScope(str, Enum):
    """What a read gap leaves unknown."""

    PROJECT = "project"  # the project is not processed this tick; its memory stays frozen
    ITEM = "item"  # one session item was ignored (unknown role, no readable project); nothing freezes
    PRS = "prs"  # the project's PRs are unknown; its CI baseline stays frozen


@dataclass(frozen=True, slots=True)
class ReadGap:
    """Something the read did not see; nobody concludes anything from its absence.

    `command` is the template, never the argv with ids: it is what the drift alert
    is keyed by. `fault` is the `AoFault` value of the failed read. `project_ids`
    names the projects the gap belongs to; only a `PROJECT` gap freezes them.
    """

    scope: GapScope
    command: str
    fault: str
    detail: str
    project_ids: tuple[str, ...] = ()
    session_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope.value,
            "command": self.command,
            "fault": self.fault,
            "detail": self.detail,
            "project_ids": list(self.project_ids),
            "session_id": self.session_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReadGap:
        raw_projects = data.get("project_ids", [])
        if not isinstance(raw_projects, list) or any(not isinstance(p, str) for p in raw_projects):
            raise ValueError("field 'project_ids' must be a list of strings")
        session_id = data.get("session_id")
        if session_id is not None and not isinstance(session_id, str):
            raise ValueError("field 'session_id' must be str or None")
        return cls(
            scope=GapScope(_require_str(data, "scope")),
            command=_require_str(data, "command"),
            fault=_require_str(data, "fault"),
            detail=_require_str(data, "detail"),
            project_ids=tuple(raw_projects),
            session_id=session_id,
        )


@dataclass(frozen=True, slots=True)
class Foto:
    schema_version: int
    machine: str
    ao_version: str
    captured_at: datetime
    projects: tuple[ProjectInfo, ...]
    sessions: tuple[SessionSnapshot, ...]
    reviews: tuple[ReviewSnapshot, ...]
    open_prs: tuple[PrSnapshot, ...]
    gh_errors: tuple[str, ...] = ()
    failed_gh_repos: tuple[str, ...] = ()
    pending_reports: tuple[PendingReport, ...] = ()
    reports_error: str | None = None
    gaps: tuple[ReadGap, ...] = ()

    def unread_projects(self) -> frozenset[str]:
        """Projects with a `PROJECT` gap: this tick treats them as outside `--only-project`."""
        return frozenset(
            pid for gap in self.gaps if gap.scope is GapScope.PROJECT for pid in gap.project_ids
        )

    def unreadable_session_ids(self) -> frozenset[str]:
        """Sessions named by a gap: the memory of known sessions never forgets them."""
        return frozenset(gap.session_id for gap in self.gaps if gap.session_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "machine": self.machine,
            "ao_version": self.ao_version,
            "captured_at": format_utc_timestamp(self.captured_at),
            "projects": [p.to_dict() for p in self.projects],
            "sessions": [s.to_dict() for s in self.sessions],
            "reviews": [r.to_dict() for r in self.reviews],
            "open_prs": [pr.to_dict() for pr in self.open_prs],
            "gh_errors": list(self.gh_errors),
            "failed_gh_repos": list(self.failed_gh_repos),
            "pending_reports": [r.to_dict() for r in self.pending_reports],
            "reports_error": self.reports_error,
            "gaps": [gap.to_dict() for gap in self.gaps],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Foto:
        if not isinstance(data, Mapping):
            raise ValueError("Foto payload must be a mapping")
        raw_projects = data.get("projects")
        raw_sessions = data.get("sessions")
        raw_reviews = data.get("reviews")
        raw_open_prs = data.get("open_prs")
        raw_gh_errors = data.get("gh_errors", [])
        raw_failed_gh_repos = data.get("failed_gh_repos", [])
        raw_pending_reports = data.get("pending_reports", [])
        raw_reports_error = data.get("reports_error")
        raw_gaps = data.get("gaps", [])  # a Foto saved before the gaps existed has none

        if not isinstance(raw_projects, list):
            raise ValueError("field 'projects' must be a list")
        if not isinstance(raw_sessions, list):
            raise ValueError("field 'sessions' must be a list")
        if not isinstance(raw_reviews, list):
            raise ValueError("field 'reviews' must be a list")
        if not isinstance(raw_open_prs, list):
            raise ValueError("field 'open_prs' must be a list")
        if not isinstance(raw_gh_errors, list) or any(
            not isinstance(err, str) for err in raw_gh_errors
        ):
            raise ValueError("field 'gh_errors' must be a list of strings")
        if not isinstance(raw_failed_gh_repos, list) or any(
            not isinstance(repo, str) for repo in raw_failed_gh_repos
        ):
            raise ValueError("field 'failed_gh_repos' must be a list of strings")
        if not isinstance(raw_pending_reports, list):
            raise ValueError("field 'pending_reports' must be a list")
        if raw_reports_error is not None and not isinstance(raw_reports_error, str):
            raise ValueError("field 'reports_error' must be str or None")
        if not isinstance(raw_gaps, list) or any(not isinstance(g, Mapping) for g in raw_gaps):
            raise ValueError("field 'gaps' must be a list of objects")

        return cls(
            schema_version=_require_int(data, "schema_version"),
            machine=_require_str(data, "machine"),
            ao_version=_require_str(data, "ao_version"),
            captured_at=parse_utc_timestamp(_require_str(data, "captured_at")),
            projects=tuple(ProjectInfo.from_dict(p) for p in raw_projects),
            sessions=tuple(SessionSnapshot.from_dict(s) for s in raw_sessions),
            reviews=tuple(ReviewSnapshot.from_dict(r) for r in raw_reviews),
            open_prs=tuple(PrSnapshot.from_dict(pr) for pr in raw_open_prs),
            gh_errors=tuple(raw_gh_errors),
            failed_gh_repos=tuple(raw_failed_gh_repos),
            pending_reports=tuple(
                PendingReport.from_dict(r) for r in raw_pending_reports
            ),
            reports_error=raw_reports_error,
            gaps=tuple(ReadGap.from_dict(g) for g in raw_gaps),
        )


@dataclass(frozen=True, slots=True)
class FotoOk:
    foto: Foto


@dataclass(frozen=True, slots=True)
class DaemonOffline:
    reason: str


@dataclass(frozen=True, slots=True)
class CliContractError:
    ao_version: str
    command: str
    detail: str
    project_id: str | None = None
    session_id: str | None = None


ReadOutcome = FotoOk | DaemonOffline | CliContractError


@dataclass(frozen=True, slots=True)
class Hecho:
    kind: FactKind
    project_id: str
    target: FactTarget
    orchestrator_id: str | None
    fact_key: str
    detected_at: datetime
    summary: str
    session_id: str | None = None
    event_at: datetime | None = None
    pr_number: int | None = None  # F2a, F2b, F3a, F3b: the PR the fact is about

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "project_id": self.project_id,
            "target": self.target,
            "orchestrator_id": self.orchestrator_id,
            "fact_key": self.fact_key,
            "detected_at": format_utc_timestamp(self.detected_at),
            "summary": self.summary,
            "session_id": self.session_id,
            "event_at": (
                format_utc_timestamp(self.event_at) if self.event_at is not None else None
            ),
            "pr_number": self.pr_number,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Hecho:
        if not isinstance(data, Mapping):
            raise ValueError("Hecho payload must be a mapping")
        orchestrator_id = data.get("orchestrator_id")
        if orchestrator_id is not None and not isinstance(orchestrator_id, str):
            raise ValueError("field 'orchestrator_id' must be str or None")
        session_id = data.get("session_id")
        if session_id is not None and not isinstance(session_id, str):
            raise ValueError("field 'session_id' must be str or None")
        event_raw = data.get("event_at")
        if event_raw is not None and not isinstance(event_raw, str):
            raise ValueError("field 'event_at' must be str or None")
        pr_number = data.get("pr_number")  # a Hecho saved before the field existed has none
        if pr_number is not None and (isinstance(pr_number, bool) or not isinstance(pr_number, int)):
            raise ValueError("field 'pr_number' must be int or None")
        return cls(
            kind=_require_literal(data, "kind", VALID_FACT_KINDS),
            project_id=_require_str(data, "project_id"),
            target=_require_literal(data, "target", VALID_FACT_TARGETS),
            orchestrator_id=orchestrator_id,
            fact_key=_require_str(data, "fact_key"),
            detected_at=parse_utc_timestamp(_require_str(data, "detected_at")),
            summary=_require_str(data, "summary"),
            session_id=session_id,
            event_at=parse_utc_timestamp(event_raw) if isinstance(event_raw, str) else None,
            pr_number=pr_number,
        )


def find_live_orchestrator(
    sessions: Sequence[SessionSnapshot],
    project_id: str,
    preferred_id: str | None = None,
) -> SessionSnapshot | None:
    """The live orchestrator of a project: the preferred one, or the newest id.

    Moved here from `dispatch` so the pure quota machine can name the coordinator a
    probe is addressed to without importing the dispatcher.
    """
    live = [
        s
        for s in sessions
        if s.project_id == project_id and s.role == "orchestrator" and not s.is_terminated
    ]
    if not live:
        return None
    if preferred_id is not None:
        for session in live:
            if session.id == preferred_id:
                return session
    return max(live, key=lambda s: (s.updated_at, s.id))


@dataclass(frozen=True, slots=True)
class DetectorConfig:
    worker_idle_seconds: int = 120
    review_stalled_seconds: int = 2700
    project_stalled_seconds: int = 7200
    worker_stall_seconds: int = 600
    cut_turn_fresh_seconds: int = 900


class HoldReason(str, Enum):
    """A filter that held a fact back this tick; the value is today's event name."""

    QUOTA = "suppressed_quota_wait"
    NONSTANDARD = "deferred_nonstandard_activity"
    SILENCED = "suppressed_silenced"
    F8_COVERED = "f8_covered_by_notice"


class Deferral(str, Enum):
    """Why a planned notice did not go out this tick."""

    ORCH_BUSY = "orch_busy"  # deferred_active / deferred_not_idle
    SEND_ERROR = "send_error"
    RECOVER_TRANSIENT = "recover_transient"  # recover_error that keeps the pending send
    NO_LIVE_ORCH = "no_live_orch"
    ESCALATED = "escalated"


EdgeKind = Literal["level", "baseline_sessions", "baseline_ci", "baseline_cut"]


@dataclass(frozen=True, slots=True)
class KindSpec:
    """Everything that is decided per fact kind, in one row.

    - `targets`: who may receive it (`F5_stalled_2h` goes to both).
    - `edge`: which memory of the past it is measured against; `level` facts are
      derived again from each Foto and only leave a mark once delivered.
    - `keeps_edge_on`: the holds and deferrals that keep an edge's evidence alive.
    - `counts_toward_streak`: a delivered notice of this kind counts as unanswered.
    - `covers_reports`: an unsent notice of this kind absorbs the same worker's F8.
    - `groups_with`: kinds it shares one notice with, for the same worker.
    """

    kind: FactKind
    targets: frozenset[FactTarget]
    edge: EdgeKind
    keeps_edge_on: frozenset[HoldReason | Deferral]
    counts_toward_streak: bool
    covers_reports: bool
    groups_with: frozenset[FactKind] = frozenset()


# An edge of F9 or F7 survives every hold and deferral; only delivery consumes it.
_EDGE_KEPT_ALWAYS: frozenset[HoldReason | Deferral] = frozenset(
    {
        HoldReason.QUOTA,
        HoldReason.NONSTANDARD,
        HoldReason.SILENCED,
        Deferral.ORCH_BUSY,
        Deferral.SEND_ERROR,
        Deferral.RECOVER_TRANSIENT,
        Deferral.NO_LIVE_ORCH,
        Deferral.ESCALATED,
    }
)
# F2b's edge is consumed by a silence or an escalation in the same tick, unlike F9 and
# F7. That is today's code, kept as it is; PR-F2b turns this row into the one above.
_CI_EDGE_KEPT: frozenset[HoldReason | Deferral] = frozenset(
    {
        HoldReason.QUOTA,
        HoldReason.NONSTANDARD,
        Deferral.ORCH_BUSY,
        Deferral.SEND_ERROR,
        Deferral.RECOVER_TRANSIENT,
    }
)
_TO_ORCH: frozenset[FactTarget] = frozenset({"orchestrator"})
_TO_DAVID: frozenset[FactTarget] = frozenset({"david"})
_NONE: frozenset[HoldReason | Deferral] = frozenset()


def _level(
    kind: FactKind,
    *,
    targets: frozenset[FactTarget] = _TO_ORCH,
    counts_toward_streak: bool = True,
    covers_reports: bool = False,
    groups_with: frozenset[FactKind] = frozenset(),
) -> KindSpec:
    return KindSpec(
        kind=kind,
        targets=targets,
        edge="level",
        keeps_edge_on=_NONE,
        counts_toward_streak=counts_toward_streak,
        covers_reports=covers_reports,
        groups_with=groups_with,
    )


KINDS: Mapping[FactKind, KindSpec] = MappingProxyType({
    spec.kind: spec
    for spec in (
        _level("F1_worker_idle", covers_reports=True, groups_with=frozenset({"F2_ci_done"})),
        _level("F2_pr_approved"),
        KindSpec(
            kind="F2_ci_done",
            targets=_TO_ORCH,
            edge="baseline_ci",
            keeps_edge_on=_CI_EDGE_KEPT,
            counts_toward_streak=True,
            covers_reports=False,
            groups_with=frozenset({"F1_worker_idle"}),
        ),
        _level("F3_review_cancelled"),
        _level("F3_review_stalled"),
        _level("F4_orch_terminated", targets=_TO_DAVID),
        _level("F5_stalled_2h", targets=frozenset({"orchestrator", "david"})),
        _level("F6_worker_hung", covers_reports=True),
        KindSpec(
            kind="F7_turn_cut",
            targets=_TO_ORCH,
            edge="baseline_cut",
            keeps_edge_on=_EDGE_KEPT_ALWAYS,
            counts_toward_streak=True,
            covers_reports=True,
        ),
        _level("F8_worker_report"),
        KindSpec(
            kind="F9_worker_new",
            targets=_TO_ORCH,
            edge="baseline_sessions",
            keeps_edge_on=_EDGE_KEPT_ALWAYS,
            counts_toward_streak=True,
            covers_reports=False,
        ),
        _level("Q_quota_back", counts_toward_streak=False),
    )
})
