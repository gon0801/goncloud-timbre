"""Pure fact detector: one function per rule over the current and previous Foto."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any

from timbre import keys
from timbre.ledger import Baseline
from timbre.models import (
    KINDS,
    QUIET_REPORT_STATES,
    ClosureSignal,
    DetectorConfig,
    FactKind,
    FactTarget,
    Foto,
    Hecho,
    PendingReport,
    PrSnapshot,
    ReviewSnapshot,
    SessionSnapshot,
    TurnSnapshot,
)
from timbre.quota import is_quota_error
from timbre.texts import (
    f1_summary,
    f2a_summary,
    f2b_summary,
    f3a_summary,
    f3b_summary,
    f5_summary,
    f6_summary,
    f7_summary,
    f8_summary,
    f9_summary,
    f10_summary,
    f11_summary,
    f12_summary,
)

# A turn AO itself gave up on: the ACP host failed the prompt after minutes of
# silence. These are the strings AO 0.15.x writes into the turn's errorMessage.
_CUT_TURN_MARKERS: tuple[str, ...] = (
    "promptstalled",
    "no acp output",
    "provider stopped responding",
    "stalled prompt",
)


def is_cut_turn_error(error: str | None) -> bool:
    """Return True when AO ended the turn because the harness stopped answering."""
    if not error:
        return False
    lowered = error.lower()
    return any(marker in lowered for marker in _CUT_TURN_MARKERS)


def _is_working(session: SessionSnapshot) -> bool:
    """Return True while the session is supposed to be producing output.

    `waiting_input` is a person's turn, not the worker's: the nonstandard alert
    already told David, and waking the coordinator cannot answer for them.
    """
    if session.activity == "waiting_input":
        return False
    if session.activity == "active":
        return True
    return session.open_turn is not None


def _stall_reference(session: SessionSnapshot) -> tuple[datetime, str] | None:
    """Start counting from the newest of the last output and the open turn's start.

    A worker resumed today after a turn from yesterday must not be declared hung on
    the first tick, and a first turn that produces nothing still has a start time.
    """
    references: list[tuple[datetime, str]] = []
    if session.progress is not None:
        references.append((session.progress.last_entry_at, "entrada"))
    if session.open_turn is not None:
        references.append((session.open_turn.started_at, "inicio"))
    if not references:
        return None
    return max(references, key=lambda item: item[0])


def _coordinator_seen_at(orch: SessionSnapshot) -> datetime:
    """The moment up to which the coordinator could already have the report.

    A turn carries whatever existed when it began, so the boundary is the newest
    turn's start, not `last_activity_at`: that one moves to the turn's *end*, which
    would swallow a report written while the coordinator was already working.
    """
    starts = [
        turn.started_at for turn in (orch.last_turn, orch.open_turn) if turn is not None
    ]
    return max(starts) if starts else orch.last_activity_at


def _unseen_reports(
    reports: Sequence[PendingReport],
    seen_at: datetime,
    captured_at: datetime,
) -> tuple[PendingReport, ...]:
    """Return the reports the coordinator has had no turn for yet."""
    return tuple(
        report
        for report in reports
        if report.state not in QUIET_REPORT_STATES
        and report.created_at > seen_at
        and report.created_at <= captured_at
    )


def _cut_turn(
    session: SessionSnapshot,
    captured_at: datetime,
    config: DetectorConfig,
) -> TurnSnapshot | None:
    """Return the newest turn AO gave up on, while it is still recent.

    A successor turn is often already running, and may even have finished before
    the coordinator is free to hear about it: AO failed the real one at 01:03:06Z
    and the next turn ended at 01:17:31Z. So the cut is looked up across every
    failed turn in the window, keyed by turn id, and bounded only by its age.
    """
    candidates = [
        turn
        for turn in (session.last_turn, *session.failed_turns)
        if turn is not None and turn.state == "failed" and is_cut_turn_error(turn.error)
    ]
    candidates = [turn for turn in candidates if not is_quota_error(turn.error)]
    if not candidates:
        return None
    newest = max(candidates, key=lambda turn: (turn.started_at, turn.id))
    finished_at = newest.ended_at
    age = (captured_at - finished_at).total_seconds()
    if age < 0 or age > config.cut_turn_fresh_seconds:
        return None
    return newest


def _open_prs(prs: Sequence[PrSnapshot], project_id: str) -> dict[int, PrSnapshot]:
    """The project's open PRs by number."""
    return {pr.number: pr for pr in prs if pr.project_id == project_id and pr.state.upper() == "OPEN"}


def _owned_prs(
    sessions: Sequence[SessionSnapshot], reviews: Sequence[ReviewSnapshot], project_id: str
) -> frozenset[int]:
    """PR numbers owned by the project's local AO sessions or reviews."""
    return frozenset(
        {num for session in sessions for num in session.pr_numbers}
        | {review.pr_number for review in reviews if review.project_id == project_id}
    )


def _has_pending_work(
    sessions: Sequence[SessionSnapshot], open_prs: Mapping[int, PrSnapshot], owned: frozenset[int]
) -> bool:
    """True if the project has an owned open PR or a live non-merged worker."""
    if any(num in owned for num in open_prs):
        return True
    return any(
        session.role == "worker" and not session.is_terminated and session.status != "merged"
        for session in sessions
    )


def _pr_owner_workers(
    p: _Project, reviews: Sequence[ReviewSnapshot], pr_number: int
) -> tuple[SessionSnapshot, ...]:
    """The project's worker sessions that own this PR, by PR link or by review."""
    reviewing = {
        review.session_id
        for review in reviews
        if review.project_id == p.id and review.pr_number == pr_number
    }
    return tuple(
        session
        for session in p.sessions
        if session.role == "worker"
        and (pr_number in session.pr_numbers or session.id in reviewing)
    )


def _worker_settled(
    session: SessionSnapshot,
    captured_at: datetime,
    idle_seconds: int,
) -> bool:
    """Return True once the worker cannot push a new head without showing activity first."""
    if session.activity == "active":
        return False
    return (captured_at - session.last_activity_at).total_seconds() >= idle_seconds


@dataclass(frozen=True, slots=True)
class Detection:
    """This tick's facts and the CI-done PRs held until their worker settles."""

    hechos: tuple[Hecho, ...]
    held_ci: frozenset[tuple[str, int]] = frozenset()


@dataclass(frozen=True, slots=True)
class _Project:
    """One project of the Foto with a coordinator, computed once per tick."""

    id: str
    orch: SessionSnapshot
    sessions: tuple[SessionSnapshot, ...]
    owned_prs: frozenset[int]
    open_prs: Mapping[int, PrSnapshot]
    has_pending_work: bool
    captured_at: datetime
    reports_by_session: Mapping[str, tuple[PendingReport, ...]]
    closure: ClosureSignal | None = None


@dataclass(slots=True)
class _Tick:
    """What every rule reads besides its project, and the CI edges held back."""

    foto: Foto
    baseline: Baseline
    config: DetectorConfig
    f1_baselines: Mapping[str, datetime]
    pr_unreadable: frozenset[str]
    held: set[tuple[str, int]] = field(default_factory=set)


# A rule reads its project and the tick, and may mark the sessions it spoke for:
# a later rule of the same project skips a marked session.
_Rule = Callable[[_Project, _Tick, set[str]], list[Hecho]]


def _fact(
    kind: FactKind,
    p: _Project,
    key: str,
    summary: str,
    *,
    target: FactTarget | None = None,
    **extra: Any,
) -> Hecho:
    """The one factory of a detected fact; its destination comes from `KINDS`."""
    targets = KINDS[kind].targets
    if target is None:
        (target,) = targets
    elif target not in targets:
        raise ValueError(f"{kind} never goes to {target}")
    return Hecho(
        kind=kind,
        project_id=p.id,
        target=target,
        orchestrator_id=p.orch.id,
        fact_key=key,
        detected_at=p.captured_at,
        summary=summary,
        **extra,
    )


def _reports_by_project(foto: Foto) -> dict[str, dict[str, list[PendingReport]]]:
    """Every pending report once, indexed by project and session for the whole tick."""
    index: dict[str, dict[str, list[PendingReport]]] = {}
    for report in foto.pending_reports:
        index.setdefault(report.project_id, {}).setdefault(report.session_id, []).append(report)
    return index


def _projects(foto: Foto, tick: _Tick, projects: frozenset[str] | None = None) -> list[_Project]:
    """Every project with a coordinator, sorted by id, with what its rules share."""
    project_ids = sorted(
        {project.id for project in foto.projects} | {session.project_id for session in foto.sessions}
    )
    reports = _reports_by_project(foto)
    found: list[_Project] = []
    for pid in project_ids:
        if projects is not None and pid not in projects:
            continue
        sessions = tuple(s for s in foto.sessions if s.project_id == pid)
        all_orchs = [s for s in sessions if s.role == "orchestrator"]
        if not all_orchs:
            continue
        live_orchs = [s for s in all_orchs if not s.is_terminated]
        orch = max(live_orchs or all_orchs, key=lambda s: (s.updated_at, s.id))
        owned = _owned_prs(sessions, foto.reviews, pid)
        open_prs = _open_prs(foto.open_prs, pid)
        by_session = MappingProxyType(
            {session_id: tuple(items) for session_id, items in reports.get(pid, {}).items()}
        )
        project = _Project(
            id=pid,
            orch=orch,
            sessions=sessions,
            owned_prs=owned,
            open_prs=open_prs,
            has_pending_work=_has_pending_work(sessions, open_prs, owned),
            captured_at=foto.captured_at,
            reports_by_session=by_session,
        )
        found.append(replace(project, closure=_project_closure(project, tick)))
    return found


def _f4(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F4: the coordinator ended while the project still has work pending."""
    if not p.has_pending_work:
        return []
    return [
        _fact(
            "F4_orch_terminated",
            p,
            keys.f4(p.id, p.orch.id, p.orch.updated_at),
            f"orchestrator {p.orch.id} terminated with pending work in {p.id}",
        )
    ]


def _f7(p: _Project, session: SessionSnapshot, cut: TurnSnapshot, cut_at: datetime) -> Hecho:
    """F7: a turn AO itself gave up on, keyed by the turn."""
    return _fact(
        "F7_turn_cut",
        p,
        keys.f7(p.id, session.id, cut.id),
        f7_summary(session.id, cut_at),
        session_id=session.id,
        event_at=cut_at,
    )


def _f6(
    p: _Project, t: _Tick, session: SessionSnapshot, cut_at: datetime | None
) -> Hecho | None:
    """F6: a worker supposed to be working whose transcript stopped moving."""
    if session.status == "merged" or not session.progress_readable:
        return None
    reference = _stall_reference(session)
    if reference is None or not _is_working(session):
        return None
    since, since_label = reference
    if cut_at is not None and since < cut_at:
        # The silence is the one the cut already reported: one notice per stall.
        return None
    stalled_seconds = int((p.captured_at - since).total_seconds())
    if stalled_seconds < t.config.worker_stall_seconds:
        return None
    step: str | None = None
    unknown_progress = False
    if session.progress is not None and session.progress.last_entry_at >= since:
        step = session.progress.last_step
    elif not session.progress_covers_turn:
        # The window started after the turn did, so silence here is ours,
        # not proof about the worker.
        unknown_progress = True
    return _fact(
        "F6_worker_hung",
        p,
        keys.f6(p.id, session.id, since),
        f6_summary(
            p.id,
            session.id,
            stalled_seconds,
            since,
            from_transcript=since_label == "entrada",
            step=step,
            unknown_progress=unknown_progress,
        ),
        session_id=session.id,
        event_at=since,
    )


def _f6_f7(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F7 a turn AO gave up on, F6 a worker that stopped producing output.

    Both wake the coordinator once per episode and mark the worker, so F1 stays quiet.
    """
    emitted: list[Hecho] = []
    for session in p.sessions:
        if session.role != "worker" or session.is_terminated:
            continue
        cut = _cut_turn(session, p.captured_at, t.config)
        cut_at: datetime | None = None
        if cut is not None:
            cut_at = cut.ended_at
            emitted.append(_f7(p, session, cut, cut_at))
            flagged.add(session.id)
        hung = _f6(p, t, session, cut_at)
        if hung is not None:
            emitted.append(hung)
            flagged.add(session.id)
    return emitted


def _f1(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F1: a live idle worker whose last activity is newer than the coordinator's."""
    emitted: list[Hecho] = []
    orch_at = p.orch.last_activity_at
    for session in p.sessions:
        if session.id in flagged:
            continue
        if (
            session.role != "worker"
            or session.is_terminated
            or session.activity != "idle"
            or session.last_activity_at <= min(orch_at, t.f1_baselines.get(session.id, orch_at))
        ):
            continue
        idle_seconds = (p.captured_at - session.last_activity_at).total_seconds()
        if idle_seconds < t.config.worker_idle_seconds:
            continue
        emitted.append(
            _fact(
                "F1_worker_idle",
                p,
                keys.f1(p.id, session.id, session.last_activity_at),
                f1_summary(session.id, idle_seconds),
                session_id=session.id,
            )
        )
    return emitted


def _f8(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F8: a report the worker left behind that AO never handed to the coordinator.

    F1's boundary is AO's turn timestamps, and a report written outside a turn never
    moves them. A notice for this worker in the same tick (F1, F6, F7) already sends
    the coordinator to the same transcript, so the dispatcher drops this one; it only
    does so while that notice is still unsent.
    """
    reports_by_session = p.reports_by_session
    seen_at = _coordinator_seen_at(p.orch)
    emitted: list[Hecho] = []
    for session in p.sessions:
        if session.role != "worker":
            continue
        unseen = _unseen_reports(reports_by_session.get(session.id, ()), seen_at, p.captured_at)
        if not unseen:
            continue
        newest = max(unseen, key=lambda report: (report.created_at, report.id))
        emitted.append(
            _fact(
                "F8_worker_report",
                p,
                keys.f8(p.id, session.id, newest.id),
                f8_summary(p.id, session.id, unseen),
                session_id=session.id,
                event_at=newest.created_at,
            )
        )
    return emitted


def _f9(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F9: a worker that was not in the baseline (the sessions Timbre already knows).

    Without a baseline (Timbre just started) every live worker would look new, so
    nothing is reported.
    """
    known = t.baseline.known_session_ids()
    if known is None:
        return []
    return [
        _fact(
            "F9_worker_new",
            p,
            keys.f9(p.id, session.id),
            f9_summary(session.id),
            session_id=session.id,
        )
        for session in p.sessions
        if session.role == "worker"
        and not session.is_terminated
        and session.id not in known
    ]


def _dead_turn(
    session: SessionSnapshot,
    captured_at: datetime,
    config: DetectorConfig,
    session_reports: Sequence[PendingReport],
    reports_error: str | None,
) -> TurnSnapshot | None:
    """The worker's last turn if it ended without its own reply, and the worker is quiet.

    A later report of that worker's own says the work went on: after the request when
    the turn completed, after the turn ended when it failed. A report written while a
    failed turn was still running proves life at that moment, not life past the
    failure, so it does not count (plan §2.5).
    """
    if session.role != "worker" or session.is_terminated or session.status == "merged":
        return None
    if session.activity != "idle" or session.open_turn is not None:
        return None
    turn = session.last_turn
    if turn is None or turn.state not in ("failed", "completed"):
        return None
    if session.last_turn_reply != "unanswered":
        return None
    if turn.state == "failed" and (is_cut_turn_error(turn.error) or is_quota_error(turn.error)):
        return None
    ended_at = turn.ended_at
    if (captured_at - ended_at).total_seconds() < config.worker_idle_seconds:
        return None
    if reports_error is not None:
        return None
    cutoff = session.last_turn_asked_at if turn.state == "completed" else ended_at
    if cutoff is None:
        return None
    if any(report.created_at >= cutoff for report in session_reports):
        return None
    return turn


def _f10(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F10: a live idle worker whose last turn ended without its own reply.

    One fact per turn, whatever the coordinator did afterwards. It marks the worker so
    F1 stays quiet, and never absorbs the worker's F8 (`covers_reports` is False).
    """
    reports_by_session = p.reports_by_session
    emitted: list[Hecho] = []
    for session in p.sessions:
        dead = _dead_turn(
            session,
            p.captured_at,
            t.config,
            reports_by_session.get(session.id, ()),
            t.foto.reports_error,
        )
        if dead is None:
            continue
        emitted.append(
            _fact(
                "F10_worker_dead",
                p,
                keys.f10(p.id, session.id, dead.id),
                f10_summary(p.id, session.id, dead),
                session_id=session.id,
                event_at=dead.ended_at,
            )
        )
        flagged.add(session.id)
    return emitted


def _review_fact(p: _Project, t: _Tick, review: ReviewSnapshot, pr: PrSnapshot) -> Hecho | None:
    """F2a approved, F3a cancelled or failed, F3b stuck: one review on the PR's head."""
    if (
        review.status == "complete"
        and review.verdict == "approved"
        and pr.ci_state in ("passing", "none")
    ):
        return _fact(
            "F2_pr_approved",
            p,
            keys.f2a(p.id, pr.number, pr.head_sha),
            f2a_summary(pr.number, pr.head_sha, pr.ci_state),
            pr_number=pr.number,
        )
    if review.status in ("cancelled", "failed"):
        return _fact(
            "F3_review_cancelled",
            p,
            keys.f3a(p.id, pr.number, review.run_id),
            f3a_summary(review.run_id, pr.number, review.status, review.session_id),
            pr_number=pr.number,
        )
    if review.status not in ("running", "pending"):
        return None
    stalled_seconds = (p.captured_at - review.created_at).total_seconds()
    if stalled_seconds < t.config.review_stalled_seconds:
        return None
    return _fact(
        "F3_review_stalled",
        p,
        keys.f3b(p.id, pr.number, review.run_id),
        f3b_summary(
            review.run_id,
            pr.number,
            int(stalled_seconds),
            review.status,
            review.session_id,
        ),
        pr_number=pr.number,
    )


def _reviews(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F2a, F3a, F3b: reviews that match the current head of an open PR of the project."""
    emitted: list[Hecho] = []
    for review in t.foto.reviews:
        if review.project_id != p.id:
            continue
        pr = p.open_prs.get(review.pr_number)
        if pr is None or review.target_sha != pr.head_sha:
            continue
        hecho = _review_fact(p, t, review, pr)
        if hecho is not None:
            emitted.append(hecho)
    return emitted


def _f2b(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F2b: CI went from pending to passing or failing on a PR this project owns.

    While a worker that owns the PR may still push, the edge is held, not reported.
    """
    emitted: list[Hecho] = []
    for num, pr in p.open_prs.items():
        if num not in p.owned_prs:
            continue
        if t.baseline.pr_ci.get((p.id, num)) != "pending":
            continue
        if pr.ci_state not in ("passing", "failing"):
            continue
        owners = _pr_owner_workers(p, t.foto.reviews, num)
        if not all(
            _worker_settled(session, p.captured_at, t.config.worker_idle_seconds)
            for session in owners
        ):
            t.held.add((p.id, num))
            continue
        emitted.append(
            _fact(
                "F2_ci_done",
                p,
                keys.f2b(p.id, num, pr.head_sha, pr.ci_state),
                f2b_summary(num, pr.head_sha, pr.ci_state),
                session_id=owners[0].id if len(owners) == 1 else None,
                pr_number=num,
            )
        )
    return emitted


def _f5(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F5: no move for `project_stalled_seconds` with work pending, to David and coordinator."""
    if not p.has_pending_work:
        return []
    timestamps = [s.last_activity_at for s in p.sessions if not s.is_terminated]
    timestamps.extend(pr.updated_at for num, pr in p.open_prs.items() if num in p.owned_prs)
    last_move = max(timestamps)
    stalled_seconds = (p.captured_at - last_move).total_seconds()
    stalled_for = t.config.project_stalled_seconds
    if stalled_seconds < stalled_for:
        return []
    bucket = max(0, int(stalled_seconds // stalled_for) - 1)
    return [
        _fact(
            "F5_stalled_2h",
            p,
            keys.f5(p.id, last_move, bucket, to_orch=False),
            f"project {p.id} stalled for {int(stalled_seconds)}s with pending work",
            target="david",
        ),
        _fact(
            "F5_stalled_2h",
            p,
            keys.f5(p.id, last_move, bucket, to_orch=True),
            f5_summary(last_move),
            target="orchestrator",
        ),
    ]


def _worker_moved_after(
    session: SessionSnapshot,
    declared_at: datetime,
    known: frozenset[str] | None,
) -> bool:
    """True if a live non-orchestrator session is active, new, or moved after `declared_at`."""
    if session.activity not in ("idle", "exited") or session.open_turn is not None:
        return True
    if known is not None and session.id not in known:
        return True
    if session.last_activity_at > declared_at or session.updated_at > declared_at:
        return True
    if session.progress is not None and session.progress.last_entry_at > declared_at:
        return True
    if session.last_turn is not None:
        ended_at = session.last_turn.ended_at
        if session.last_turn.started_at > declared_at or ended_at > declared_at:
            return True
    return False


def _project_closure(p: _Project, t: _Tick) -> ClosureSignal | None:
    """Return the active closure declaration when the project is closed this tick."""
    if p.orch.is_terminated:
        return None
    closure = p.orch.closure
    if closure is None or closure.kind != "closed":
        return None
    declared_at = closure.declared_at
    if declared_at > p.captured_at:
        return None
    if t.foto.reports_error is not None or p.id in t.pr_unreadable:
        return None
    if any(num in p.owned_prs for num in p.open_prs):
        return None
    known = t.baseline.known_session_ids()
    for session in p.sessions:
        if session.role == "orchestrator" or session.is_terminated:
            continue
        if _worker_moved_after(session, declared_at, known):
            return None
    seen_at = _coordinator_seen_at(p.orch)
    for session in p.sessions:
        if session.role != "worker":
            continue
        for report in p.reports_by_session.get(session.id, ()):
            if report.created_at > declared_at or _unseen_reports(
                (report,), seen_at, p.captured_at
            ):
                return None
    return closure


def _f11(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F11: the project's live coordinator declared explicit closure with no later work."""
    closure = p.closure
    assert closure is not None
    return [
        _fact(
            "F11_project_closed",
            p,
            keys.f11(p.id, p.orch.id, closure.id),
            f11_summary(closure.summary),
            event_at=closure.declared_at,
        )
    ]


def _f12(p: _Project, t: _Tick, flagged: set[str]) -> list[Hecho]:
    """F12: a worker that keeps producing output in one turn without moving its PR.

    F6 sees silence; this sees the opposite, a worker busy going in circles. The stretch
    starts at the newest of the open turn's start and the last move of its open PRs, so a
    push or a new request starts another one. It cannot tell a long test from a loop, and
    the notice says so, which is why it never counts as an unanswered alert. When the last
    move of any of its PRs is unknown (unreadable repo, or a PR already closed or merged)
    there is no fact: the stretch would start too early and sound twice.
    """
    if p.id in t.pr_unreadable:
        return []
    emitted: list[Hecho] = []
    for session in p.sessions:
        if session.id in flagged or session.role != "worker" or session.is_terminated:
            continue
        if session.activity != "active" or session.status == "merged" or session.open_turn is None:
            continue
        if any(num not in p.open_prs for num in session.pr_numbers):
            continue
        moves = [p.open_prs[num].updated_at for num in session.pr_numbers]
        since = max([session.open_turn.started_at, *moves])
        seconds = (p.captured_at - since).total_seconds()
        if seconds < t.config.worker_no_push_seconds:
            continue
        emitted.append(
            _fact(
                "F12_worker_no_push",
                p,
                keys.f12(p.id, session.id, since),
                f12_summary(session.id, seconds, since),
                session_id=session.id,
                event_at=since,
            )
        )
    return emitted


# The rules of a project whose coordinator is alive, in order: F6/F7 mark the
# sessions they spoke for before F1 and F12 look at them, and F10 adds a dead worker the
# same way. A terminated coordinator gets only `_f4`; a closed project gets `_f11`.
_RULES: tuple[_Rule, ...] = (_f6_f7, _f10, _f1, _f8, _f9, _f12, _reviews, _f2b, _f5)


def _remembered_cuts(
    t: _Tick,
    project_index: Mapping[str, _Project],
    projects: frozenset[str] | None,
) -> tuple[list[Hecho], dict[str, frozenset[str]]]:
    """The F7 cuts seen on an earlier tick and not delivered yet, keyed as before.

    AO's transcript window scrolls past a cut; the memo keeps it alive until it is
    sent or it stops being recent. A cut whose coordinator is gone waits for the
    next tick, exactly as `_remember_cuts` did. A replayed cut also marks its
    session so F1 does not add a second send for the same stop; `detect` drops the
    replay a fresh cut already explains.
    """
    replayed: list[Hecho] = []
    sessions: dict[str, set[str]] = {}
    for key, memo in t.baseline.cut_items():
        if projects is not None and memo.project_id not in projects:
            continue
        project = project_index.get(memo.project_id)
        if project is None or project.orch.is_terminated:
            continue
        closure = project.closure
        if closure is not None and memo.cut_at <= closure.declared_at:
            continue
        if (t.foto.captured_at - memo.cut_at).total_seconds() > t.config.cut_turn_fresh_seconds:
            continue
        replayed.append(
            _fact("F7_turn_cut", project, key, memo.summary, session_id=memo.session_id)
        )
        if memo.session_id is not None:
            sessions.setdefault(memo.project_id, set()).add(memo.session_id)
    return replayed, {pid: frozenset(ids) for pid, ids in sessions.items()}


def detect(
    foto: Foto,
    *,
    baseline: Baseline | None = None,
    projects: frozenset[str] | None = None,
    f1_anchors: Mapping[str, datetime] | None = None,
    config: DetectorConfig = DetectorConfig(),
) -> Detection:
    """Detect deterministic facts from the real Foto and its edge baseline.

    `baseline` is what the coordinator has already been told (F9 sessions, F2b CI and
    F7 cuts). `projects` is the set this tick may act on; a project outside it gets
    no facts and its memory is left to `Baseline.advance`. `f1_anchors` maps a worker
    to the coordinator activity its F1 is measured against when a newer coordinator
    turn was only the F9 wake about that worker.
    """
    active = baseline if baseline is not None else Baseline()
    tick = _Tick(
        foto=foto,
        baseline=active,
        config=config,
        f1_baselines=f1_anchors or {},
        pr_unreadable=foto.pr_unreadable_projects(),
    )
    project_index = {project.id: project for project in _projects(foto, tick, projects)}
    replayed, replayed_sessions = _remembered_cuts(tick, project_index, projects)
    emitted: list[Hecho] = []
    for project in project_index.values():
        flagged: set[str] = set(replayed_sessions.get(project.id, ()))
        if project.orch.is_terminated:
            rules: Sequence[_Rule] = (_f4,)
        elif project.closure is not None:
            rules = (_f11,)
        else:
            rules = _RULES
        for rule in rules:
            emitted.extend(rule(project, tick, flagged))

    deduped: dict[str, Hecho] = {}
    for hecho in emitted:
        deduped.setdefault(hecho.fact_key, hecho)
    fresh = sorted(deduped.values(), key=lambda h: (h.project_id, h.kind, h.fact_key))
    fresh_keys = frozenset(hecho.fact_key for hecho in fresh)
    replayed = [hecho for hecho in replayed if hecho.fact_key not in fresh_keys]
    return Detection(
        hechos=tuple(fresh) + tuple(replayed),
        held_ci=frozenset(tick.held),
    )
