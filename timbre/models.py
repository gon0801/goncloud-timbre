"""Typed domain models and Foto serialization for goncloud-timbre."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import re
from types import MappingProxyType
from typing import Literal, cast, get_args

from timbre.codec import (
    JsonModel,
    choice,
    count,
    enumeration,
    flag,
    moment,
    nested,
    series,
    text,
)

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
TurnReply = Literal["answered", "unanswered", "unknown"]
ClosureKind = Literal["closed", "reopened"]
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
    "F10_worker_dead",
    "F11_project_closed",
    "Q_quota_back",
]
FactTarget = Literal["orchestrator", "david"]

VALID_SESSION_ROLES: frozenset[str] = frozenset(get_args(SessionRole))
VALID_ACTIVITY_STATES: frozenset[str] = frozenset(get_args(ActivityState))
RAW_ACTIVITY_STATES: frozenset[str] = VALID_ACTIVITY_STATES - {"unknown"}
VALID_TURN_STATES: frozenset[str] = frozenset(get_args(TurnState))
VALID_TURN_REPLIES: frozenset[str] = frozenset(get_args(TurnReply))
VALID_CLOSURE_KINDS: frozenset[str] = frozenset(get_args(ClosureKind))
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


_MOMENT = moment(format_utc_timestamp, parse_utc_timestamp)
_OPTIONAL_MOMENT = moment(format_utc_timestamp, parse_utc_timestamp, optional=True, early=True)


@dataclass(frozen=True, slots=True)
class ProjectInfo(JsonModel):
    id: str
    github_repo: str | None

    _fields = (("id", text()), ("github_repo", text(optional=True, early=True)))


@dataclass(frozen=True, slots=True)
class TurnSnapshot(JsonModel):
    """A turn of a session, as reported by the public AO CLI."""

    id: str
    state: TurnState
    started_at: datetime
    completed_at: datetime | None
    error: str | None

    _fields = (
        ("id", text()),
        ("state", choice(VALID_TURN_STATES)),
        ("started_at", _MOMENT),
        ("completed_at", _OPTIONAL_MOMENT),
        ("error", text(optional=True, early=True)),
    )

    @property
    def ended_at(self) -> datetime:
        """When the turn stopped moving: its completion, or its start if it never did."""
        return self.completed_at or self.started_at


@dataclass(frozen=True, slots=True)
class ProgressSnapshot(JsonModel):
    """Newest durable transcript entry: the only sign that a session is moving.

    AO's `activity` flag says what the harness believes, not whether output kept
    coming. A session can sit at `active` for an hour with no new entry.
    """

    last_entry_at: datetime
    last_step: str
    turn_id: str | None = None

    _fields = (("last_entry_at", _MOMENT), ("last_step", text()), ("turn_id", text(optional=True, early=True)))


@dataclass(frozen=True, slots=True)
class PendingReport(JsonModel):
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

    _fields = (
        ("id", text()), ("session_id", text()), ("project_id", text()),
        ("state", text()), ("created_at", _MOMENT),
    )


@dataclass(frozen=True, slots=True)
class ClosureSignal(JsonModel):
    """Explicit closure or reopen declaration read from the orchestrator's transcript."""

    id: str
    kind: ClosureKind
    declared_at: datetime
    summary: str

    _fields = (
        ("id", text()),
        ("kind", choice(VALID_CLOSURE_KINDS)),
        ("declared_at", _MOMENT),
        ("summary", text()),
    )


@dataclass(frozen=True, slots=True)
class SessionSnapshot(JsonModel):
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
    last_turn_reply: TurnReply = "unknown"
    last_turn_asked_at: datetime | None = None
    closure: ClosureSignal | None = None

    _fields = (
        ("id", text()),
        ("project_id", text()),
        ("role", choice(VALID_SESSION_ROLES)),
        ("status", text()),
        ("activity", choice(VALID_ACTIVITY_STATES)),
        ("is_terminated", flag()),
        ("last_activity_at", _MOMENT),
        ("updated_at", _MOMENT),
        ("pr_numbers", series("a list of ints", item=int)),
        ("last_turn", nested(TurnSnapshot, early=True)),
        ("activity_detail", text(optional=True, word="null", early=True)),
        ("progress", nested(ProgressSnapshot, early=True)),
        ("open_turn", nested(TurnSnapshot, early=True)),
        ("failed_turns", series("a list", model=TurnSnapshot, missing=[])),
        ("completed_turns", series("a list", model=TurnSnapshot, missing=[])),
        ("progress_readable", flag(True, early=True)),
        ("progress_covers_turn", flag(True, early=True)),
        ("last_turn_reply", choice(VALID_TURN_REPLIES, missing="unknown", early=True)),
        ("last_turn_asked_at", _OPTIONAL_MOMENT),
        ("closure", nested(ClosureSignal, early=True)),
    )

    @property
    def is_nonstandard(self) -> bool:
        """A live session in an activity Timbre neither wakes nor understands."""
        return not self.is_terminated and self.activity in ("waiting_input", "unknown")


@dataclass(frozen=True, slots=True)
class ReviewSnapshot(JsonModel):
    session_id: str
    project_id: str
    pr_number: int
    target_sha: str
    run_id: str
    status: ReviewStatus
    verdict: str
    created_at: datetime

    _fields = (
        ("session_id", text()),
        ("project_id", text()),
        ("pr_number", count()),
        ("target_sha", text()),
        ("run_id", text()),
        ("status", choice(VALID_REVIEW_STATUSES)),
        ("verdict", text()),
        ("created_at", _MOMENT),
    )


@dataclass(frozen=True, slots=True)
class PrSnapshot(JsonModel):
    project_id: str
    number: int
    state: str
    head_sha: str
    ci_state: CiState
    updated_at: datetime

    _fields = (
        ("project_id", text()),
        ("number", count()),
        ("state", text()),
        ("head_sha", text()),
        ("ci_state", choice(VALID_CI_STATES)),
        ("updated_at", _MOMENT),
    )


class GapScope(str, Enum):
    """What a read gap leaves unknown."""

    PROJECT = "project"  # the project is not processed this tick; its memory stays frozen
    ITEM = "item"  # one session item was ignored (unknown role, no readable project); nothing freezes
    PRS = "prs"  # the project's PRs are unknown; its CI baseline stays frozen


@dataclass(frozen=True, slots=True)
class ReadGap(JsonModel):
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

    _fields = (
        ("scope", enumeration(GapScope)),
        ("command", text()),
        ("fault", text()),
        ("detail", text()),
        ("project_ids", series("a list of strings", item=str, missing=[])),
        ("session_id", text(optional=True, early=True)),
    )


@dataclass(frozen=True, slots=True)
class Foto(JsonModel):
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

    _payload = "Foto"
    _fields = (
        ("schema_version", count()),
        ("machine", text()),
        ("ao_version", text()),
        ("captured_at", _MOMENT),
        ("projects", series("a list", model=ProjectInfo)),
        ("sessions", series("a list", model=SessionSnapshot)),
        ("reviews", series("a list", model=ReviewSnapshot)),
        ("open_prs", series("a list", model=PrSnapshot)),
        ("gh_errors", series("a list of strings", item=str, missing=[])),
        ("failed_gh_repos", series("a list of strings", item=str, missing=[])),
        ("pending_reports", series("a list", model=PendingReport, missing=[])),
        ("reports_error", text(optional=True, early=True)),
        ("gaps", series("a list of objects", item=Mapping, model=ReadGap, missing=[])),
    )

    def unread_projects(self) -> frozenset[str]:
        """Projects with a `PROJECT` gap: this tick treats them as outside `--only-project`."""
        return frozenset(
            pid for gap in self.gaps if gap.scope is GapScope.PROJECT for pid in gap.project_ids
        )

    def unreadable_session_ids(self) -> frozenset[str]:
        """Sessions named by a gap: the memory of known sessions never forgets them."""
        return frozenset(gap.session_id for gap in self.gaps if gap.session_id)

    def pr_unreadable_projects(self) -> frozenset[str]:
        """Projects whose open PRs are unknown this tick (a `PRS` gap or failed `gh` repo)."""
        failed_repos = {repo.lower() for repo in self.failed_gh_repos}
        from_gaps = {
            pid for gap in self.gaps if gap.scope is GapScope.PRS for pid in gap.project_ids
        }
        if not failed_repos:
            return frozenset(from_gaps)
        from_gh = {
            project.id
            for project in self.projects
            if project.github_repo and project.github_repo.lower() in failed_repos
        }
        return frozenset(from_gaps | from_gh)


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
class Hecho(JsonModel):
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

    _payload = "Hecho"
    _fields = (
        ("kind", choice(VALID_FACT_KINDS)),
        ("project_id", text()),
        ("target", choice(VALID_FACT_TARGETS)),
        ("orchestrator_id", text(optional=True, early=True)),
        ("fact_key", text()),
        ("detected_at", _MOMENT),
        ("summary", text()),
        ("session_id", text(optional=True, early=True)),
        ("event_at", _OPTIONAL_MOMENT),
        ("pr_number", count(optional=True, early=True)),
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


class AlertPhase(Enum):
    """When in the tick a queued alert may be tried again."""

    EARLY = 1  # before reading AO: nothing it needs depends on the current state
    AFTER_FOTO = 2  # quota_wait: only once a live coordinator of the project is known
    AFTER_QUOTA = 3  # F5: dropped if the project is waiting for a provider


EdgeKind = Literal["level", "baseline_sessions", "baseline_ci", "baseline_cut"]

_TO_ORCH: frozenset[FactTarget] = frozenset({"orchestrator"})
_TO_DAVID: frozenset[FactTarget] = frozenset({"david"})


@dataclass(frozen=True, slots=True)
class KindSpec:
    """Everything that is decided per fact kind, in one row.

    - `targets`: who may receive it (`F5_stalled_2h` goes to both).
    - `edge`: the memory a fact of this kind is measured against; `level` facts are
      derived again from each Foto and leave a mark once delivered, while
      `baseline_sessions`, `baseline_ci` and `baseline_cut` name the memory that
      keeps an F9, an F2b and an F7.
    - `counts_toward_streak`: a delivered notice of this kind counts as unanswered.
    - `covers_reports`: an unsent notice of this kind absorbs the same worker's F8.
    - `absorbed_by_cover`: an unsent notice of a `covers_reports` kind absorbs this.
    - `groups_with`: kinds it shares one notice with, for the same worker.
    - `covers_idle`: a delivered notice of this kind answers the same worker's F1.
    - `sticky`: its delivery mark never expires under `Marks.prune`.
    - `bypasses_quota`: a project in a provider wait still sounds this kind.
    - `alert_phase`: the tick phase where its queued Telegram is tried again.
    """

    kind: FactKind
    targets: frozenset[FactTarget] = _TO_ORCH
    edge: EdgeKind = "level"
    counts_toward_streak: bool = True
    covers_reports: bool = False
    absorbed_by_cover: bool = False
    groups_with: frozenset[FactKind] = frozenset()
    covers_idle: bool = False
    sticky: bool = False
    bypasses_quota: bool = False
    alert_phase: AlertPhase = AlertPhase.EARLY


KINDS: Mapping[FactKind, KindSpec] = MappingProxyType({
    spec.kind: spec
    for spec in (
        KindSpec("F1_worker_idle", covers_reports=True, groups_with=frozenset({"F2_ci_done"})),
        KindSpec("F2_pr_approved"),
        KindSpec("F2_ci_done", edge="baseline_ci", groups_with=frozenset({"F1_worker_idle"})),
        KindSpec("F3_review_cancelled"),
        KindSpec("F3_review_stalled"),
        KindSpec("F4_orch_terminated", targets=_TO_DAVID, bypasses_quota=True),
        KindSpec(
            "F5_stalled_2h",
            targets=frozenset({"orchestrator", "david"}),
            alert_phase=AlertPhase.AFTER_QUOTA,
        ),
        KindSpec("F6_worker_hung", covers_reports=True),
        KindSpec("F7_turn_cut", edge="baseline_cut", covers_reports=True, covers_idle=True),
        KindSpec("F8_worker_report", absorbed_by_cover=True),
        KindSpec("F9_worker_new", edge="baseline_sessions"),
        KindSpec("F10_worker_dead", covers_idle=True),
        KindSpec("F11_project_closed", targets=_TO_DAVID, sticky=True),
        KindSpec("Q_quota_back", counts_toward_streak=False),
    )
})
