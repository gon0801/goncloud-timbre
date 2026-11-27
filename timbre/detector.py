"""Pure F1-F5 fact detector operating exclusively on Foto snapshots."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from timbre.models import (
    MAX_NOTICE_LEN,
    QUIET_REPORT_STATES,
    DetectorConfig,
    Foto,
    Hecho,
    PendingReport,
    SessionSnapshot,
    TurnSnapshot,
    format_utc_timestamp,
)
from timbre.quota import is_quota_error

_F1_ACTION = (
    "Lee el último reporte: ao session get {session} --transcript 20. "
    "Si dejó un lote en segundo plano, pídele vigilarlo dentro del turno y "
    "reportar al acabar (no esperes sin turno). "
    "Si llegan reportes viejos, compáralos con el estado actual."
)

_F6_ACTION = (
    "Lee el estado real: ao session get {session} --transcript 60. "
    "Si ya terminó, sigue el plan; si no, reanúdalo con ao send "
    "o reinícialo con ao spawn, sin cambiar de modelo."
)

_F7_ACTION = (
    "Revisa qué alcanzó a hacer: ao session get {session} --transcript 20. "
    "Si el trabajo quedó a medias, reanúdalo con ao send o reinícialo sin cambiar de modelo."
)

_F8_ACTION = (
    "Lee el último reporte: ao session get {session} --transcript 20. "
    "Compáralo con el estado actual y sigue el plan desde ahí."
)

_F9_ACTION = (
    "Trabajador nuevo; lee su encargo: ao session get {session} --transcript 40. "
    "Si lo lanzaste tú y ya cumple la Compuerta de plan, no hagas nada; si no, "
    "adóptalo y aplícale la Compuerta de plan antes de que siga programando."
)


def f9_fact_key(project_id: str, session_id: str) -> str:
    """The one F9 episode of a worker: its first appearance."""
    return f"f9:{project_id}:{session_id}"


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


def _hung_summary(
    project_id: str,
    session_id: str,
    stalled_seconds: int,
    since: datetime,
    since_label: str,
    step: str,
    action: str,
    *,
    unknown_progress: bool = False,
) -> str:
    """Build the F6 notice so the action survives the message cap undamaged.

    The glimpsed last step is the only variable part: it shrinks to whatever the
    rest of the notice leaves, so no listener ever receives a cut-off action.
    """
    prefix = f"[TIMBRE] F6_worker_hung ({project_id}): "
    silence = "sin salida visible" if unknown_progress else "sin avance"
    head = (
        f"{session_id} lleva {stalled_seconds}s {silence} "
        f"({since_label} {format_utc_timestamp(since)}; último paso: "
    )
    tail = f"). {action}"
    budget = MAX_NOTICE_LEN - len(prefix) - len(head) - len(tail)
    collapsed = " ".join(step.split())
    if budget < 12:
        viewed = "sin detalle"
    else:
        viewed = collapsed[:budget] or "sin detalle"
    return f"{head}{viewed}{tail}"


def _report_summary(
    project_id: str,
    session_id: str,
    reports: tuple[PendingReport, ...],
) -> str:
    """Build the F8 notice, keeping the action whole under the message cap."""
    newest = max(reports, key=lambda report: (report.created_at, report.id))
    when = format_utc_timestamp(newest.created_at.replace(microsecond=0))
    if len(reports) == 1:
        head = f"{session_id} dejó un reporte sin entregar ({when}). "
    else:
        head = (
            f"{session_id} dejó {len(reports)} reportes sin entregar "
            f"(el último {when}). "
        )
    action = _F8_ACTION.format(session=session_id)
    prefix = f"[TIMBRE] F8_worker_report ({project_id}): "
    budget = MAX_NOTICE_LEN - len(prefix) - len(action)
    if len(head) > budget:
        head = head[: max(budget, 0)]
    return f"{head}{action}"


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
    finished_at = newest.completed_at or newest.started_at
    age = (captured_at - finished_at).total_seconds()
    if age < 0 or age > config.cut_turn_fresh_seconds:
        return None
    return newest


def _owned_prs(curr_foto: Foto, project_id: str) -> set[int]:
    """Return PR numbers owned by this project's local AO sessions or reviews."""
    return {
        num
        for session in curr_foto.sessions
        if session.project_id == project_id
        for num in session.pr_numbers
    } | {
        review.pr_number
        for review in curr_foto.reviews
        if review.project_id == project_id
    }


def _has_pending_work(
    curr_foto: Foto,
    project_id: str,
    owned_prs: set[int] | None = None,
) -> bool:
    """Return True if project has an owned open PR or a live non-merged worker."""
    resolved_owned = _owned_prs(curr_foto, project_id) if owned_prs is None else owned_prs
    has_open_pr = any(
        pr.project_id == project_id
        and pr.state.upper() == "OPEN"
        and pr.number in resolved_owned
        for pr in curr_foto.open_prs
    )
    if has_open_pr:
        return True
    return any(
        session.project_id == project_id
        and session.role == "worker"
        and not session.is_terminated
        and session.status != "merged"
        for session in curr_foto.sessions
    )


def _pr_owner_workers(
    curr_foto: Foto,
    project_id: str,
    pr_number: int,
) -> tuple[SessionSnapshot, ...]:
    """Return the project's worker sessions that own this PR, by PR link or by review."""
    reviewing = {
        review.session_id
        for review in curr_foto.reviews
        if review.project_id == project_id and review.pr_number == pr_number
    }
    return tuple(
        session
        for session in curr_foto.sessions
        if session.project_id == project_id
        and session.role == "worker"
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
    """This tick's facts, plus the CI-done PRs held until their worker settles."""

    hechos: tuple[Hecho, ...]
    held_ci_prs: frozenset[tuple[str, int]] = frozenset()


def detect(
    prev_foto: Foto | None,
    curr_foto: Foto,
    *,
    config: DetectorConfig = DetectorConfig(),
) -> tuple[Hecho, ...]:
    """Detect deterministic F1-F5 facts from previous and current Foto snapshots."""
    return detect_with_held(prev_foto, curr_foto, config=config).hechos


def detect_with_held(
    prev_foto: Foto | None,
    curr_foto: Foto,
    *,
    config: DetectorConfig = DetectorConfig(),
    f1_baselines: Mapping[str, datetime] | None = None,
) -> Detection:
    """Detect facts and report which finished-CI PRs wait for their worker to settle.

    `f1_baselines` maps a worker to the coordinator activity its F1 is measured
    against when a newer coordinator turn was only the F9 wake about that worker.
    """
    baselines = f1_baselines or {}
    project_ids = sorted(
        {project.id for project in curr_foto.projects}
        | {session.project_id for session in curr_foto.sessions}
    )

    emitted: list[Hecho] = []
    held: set[tuple[str, int]] = set()
    prev_session_ids = (
        None if prev_foto is None else {session.id for session in prev_foto.sessions}
    )

    for pid in project_ids:
        project_sessions = [s for s in curr_foto.sessions if s.project_id == pid]
        all_orchs = [s for s in project_sessions if s.role == "orchestrator"]
        if not all_orchs:
            continue

        live_orchs = [s for s in all_orchs if not s.is_terminated]
        orch = (
            max(live_orchs, key=lambda s: (s.updated_at, s.id))
            if live_orchs
            else max(all_orchs, key=lambda s: (s.updated_at, s.id))
        )

        owned_prs = _owned_prs(curr_foto, pid)

        if orch.is_terminated:
            if _has_pending_work(curr_foto, pid, owned_prs):
                emitted.append(
                    Hecho(
                        kind="F4_orch_terminated",
                        project_id=pid,
                        target="david",
                        orchestrator_id=orch.id,
                        fact_key=f"f4:{pid}:{orch.id}:{format_utc_timestamp(orch.updated_at)}",
                        detected_at=curr_foto.captured_at,
                        summary=f"orchestrator {orch.id} terminated with pending work in {pid}",
                    )
                )
            continue

        # F6/F7: a worker that is supposed to be working but stopped producing output, and
        # a turn AO itself gave up on. Both wake the coordinator once per episode.
        flagged_sessions: set[str] = set()
        for session in project_sessions:
            if session.role != "worker" or session.is_terminated:
                continue

            cut = _cut_turn(session, curr_foto.captured_at, config)
            cut_at: datetime | None = None
            if cut is not None:
                cut_at = cut.completed_at or cut.started_at
                emitted.append(
                    Hecho(
                        kind="F7_turn_cut",
                        project_id=pid,
                        target="orchestrator",
                        orchestrator_id=orch.id,
                        fact_key=f"f7:{pid}:{session.id}:{cut.id}",
                        detected_at=curr_foto.captured_at,
                        summary=f"AO cortó el turno de {session.id} por falta de respuesta "
                        f"(falló {format_utc_timestamp(cut_at)}). "
                        + _F7_ACTION.format(session=session.id),
                        session_id=session.id,
                        event_at=cut_at,
                    )
                )
                flagged_sessions.add(session.id)

            if session.status == "merged" or not session.progress_readable:
                continue

            reference = _stall_reference(session)
            if reference is None or not _is_working(session):
                continue
            since, since_label = reference
            if cut_at is not None and since < cut_at:
                # The silence is the one the cut already reported: one notice per stall.
                continue
            stalled_seconds = int((curr_foto.captured_at - since).total_seconds())
            if stalled_seconds < config.worker_stall_seconds:
                continue
            step = "ninguna salida desde que empezó el turno"
            unknown_progress = False
            if (
                session.progress is not None
                and session.progress.last_entry_at >= since
            ):
                step = session.progress.last_step
            elif not session.progress_covers_turn:
                # The window started after the turn did, so silence here is ours,
                # not proof about the worker.
                unknown_progress = True
                step = "no puedo saber si avanza"
            emitted.append(
                Hecho(
                    kind="F6_worker_hung",
                    project_id=pid,
                    target="orchestrator",
                    orchestrator_id=orch.id,
                    fact_key=f"f6:{pid}:{session.id}:{format_utc_timestamp(since)}",
                    detected_at=curr_foto.captured_at,
                    summary=_hung_summary(
                        pid,
                        session.id,
                        stalled_seconds,
                        since,
                        "última entrada" if since_label == "entrada" else "empezó el turno",
                        step,
                        _F6_ACTION.format(session=session.id),
                        unknown_progress=unknown_progress,
                    ),
                    session_id=session.id,
                    event_at=since,
                )
            )
            flagged_sessions.add(session.id)

        # F1: live idle worker whose last activity is strictly newer than the orchestrator's
        for session in project_sessions:
            if session.id in flagged_sessions:
                continue
            if (
                session.role == "worker"
                and not session.is_terminated
                and session.activity == "idle"
                and session.last_activity_at
                > min(orch.last_activity_at, baselines.get(session.id, orch.last_activity_at))
            ):
                idle_seconds = (
                    curr_foto.captured_at - session.last_activity_at
                ).total_seconds()
                if idle_seconds >= config.worker_idle_seconds:
                    emitted.append(
                        Hecho(
                            kind="F1_worker_idle",
                            project_id=pid,
                            target="orchestrator",
                            orchestrator_id=orch.id,
                            fact_key=(
                                f"f1:{pid}:{session.id}:"
                                f"{format_utc_timestamp(session.last_activity_at)}"
                            ),
                            detected_at=curr_foto.captured_at,
                            summary=(
                                f"{int(idle_seconds)}s sin actividad. "
                                + _F1_ACTION.format(session=session.id)
                            ),
                            session_id=session.id,
                        )
                    )
                    flagged_sessions.add(session.id)

        # F8: a report the worker left behind that AO never handed to the coordinator.
        # F1's boundary is AO's turn timestamps, and a report written outside a turn
        # never moves them. A notice for this worker in the same tick (F1, F6, F7)
        # already sends the coordinator to the same transcript, so the dispatcher
        # drops this one; it only does so while that notice is still unsent.
        reports_by_session: dict[str, list[PendingReport]] = {}
        for report in curr_foto.pending_reports:
            if report.project_id == pid:
                reports_by_session.setdefault(report.session_id, []).append(report)
        seen_at = _coordinator_seen_at(orch)
        for session in project_sessions:
            if session.role != "worker":
                continue
            unseen = _unseen_reports(
                reports_by_session.get(session.id, ()),
                seen_at,
                curr_foto.captured_at,
            )
            if not unseen:
                continue
            newest = max(unseen, key=lambda report: (report.created_at, report.id))
            emitted.append(
                Hecho(
                    kind="F8_worker_report",
                    project_id=pid,
                    target="orchestrator",
                    orchestrator_id=orch.id,
                    fact_key=f"f8:{pid}:{session.id}:{newest.id}",
                    detected_at=curr_foto.captured_at,
                    summary=_report_summary(pid, session.id, unseen),
                    session_id=session.id,
                    event_at=newest.created_at,
                )
            )

        # F9: a worker that was not in the previous Foto. Without one (Timbre just
        # started) every live worker would look new, so nothing is reported.
        if prev_session_ids is not None:
            for session in project_sessions:
                if (
                    session.role != "worker"
                    or session.is_terminated
                    or session.id in prev_session_ids
                ):
                    continue
                emitted.append(
                    Hecho(
                        kind="F9_worker_new",
                        project_id=pid,
                        target="orchestrator",
                        orchestrator_id=orch.id,
                        fact_key=f9_fact_key(pid, session.id),
                        detected_at=curr_foto.captured_at,
                        summary=_F9_ACTION.format(session=session.id),
                        session_id=session.id,
                    )
                )

        open_prs = {
            pr.number: pr
            for pr in curr_foto.open_prs
            if pr.project_id == pid and pr.state.upper() == "OPEN"
        }

        # F2a, F3a, F3b: reviews matching an open PR in this project
        for review in curr_foto.reviews:
            if review.project_id != pid:
                continue
            pr = open_prs.get(review.pr_number)
            if pr is None:
                continue
            if review.target_sha != pr.head_sha:
                continue

            if (
                review.status == "complete"
                and review.verdict == "approved"
                and pr.ci_state in ("passing", "none")
            ):
                emitted.append(
                    Hecho(
                        kind="F2_pr_approved",
                        project_id=pid,
                        target="orchestrator",
                        orchestrator_id=orch.id,
                        fact_key=f"f2a:{pid}:pr{pr.number}:{pr.head_sha}",
                        detected_at=curr_foto.captured_at,
                        summary=(
                            f"PR #{pr.number} approved on {pr.head_sha[:8]} "
                            f"with CI {pr.ci_state}"
                        ),
                    )
                )
            elif review.status in ("cancelled", "failed"):
                emitted.append(
                    Hecho(
                        kind="F3_review_cancelled",
                        project_id=pid,
                        target="orchestrator",
                        orchestrator_id=orch.id,
                        fact_key=f"f3a:{pid}:pr{pr.number}:{review.run_id}",
                        detected_at=curr_foto.captured_at,
                        summary=f"PR #{pr.number} review {review.run_id} {review.status}",
                    )
                )
            elif review.status in ("running", "pending"):
                stalled_seconds = (
                    curr_foto.captured_at - review.created_at
                ).total_seconds()
                if stalled_seconds >= config.review_stalled_seconds:
                    emitted.append(
                        Hecho(
                            kind="F3_review_stalled",
                            project_id=pid,
                            target="orchestrator",
                            orchestrator_id=orch.id,
                            fact_key=f"f3b:{pid}:pr{pr.number}:{review.run_id}",
                            detected_at=curr_foto.captured_at,
                            summary=(
                                f"PR #{pr.number} review {review.run_id} "
                                f"{review.status} for {int(stalled_seconds)}s"
                            ),
                        )
                    )

        # F2b: CI transition from pending to passing/failing on a PR owned by this project
        if prev_foto is not None:
            prev_open_prs = {
                pr.number: pr
                for pr in prev_foto.open_prs
                if pr.project_id == pid and pr.state.upper() == "OPEN"
            }
            for num, pr in open_prs.items():
                if num not in owned_prs:
                    continue
                prev_pr = prev_open_prs.get(num)
                if (
                    prev_pr is not None
                    and prev_pr.ci_state == "pending"
                    and pr.ci_state in ("passing", "failing")
                ):
                    owners = _pr_owner_workers(curr_foto, pid, num)
                    if not all(
                        _worker_settled(
                            session, curr_foto.captured_at, config.worker_idle_seconds
                        )
                        for session in owners
                    ):
                        held.add((pid, num))
                        continue
                    emitted.append(
                        Hecho(
                            kind="F2_ci_done",
                            project_id=pid,
                            target="orchestrator",
                            orchestrator_id=orch.id,
                            fact_key=f"f2b:{pid}:pr{num}:{pr.head_sha}:{pr.ci_state}",
                            detected_at=curr_foto.captured_at,
                            summary=(
                                f"PR #{num} CI pending -> {pr.ci_state} "
                                f"on {pr.head_sha[:8]}"
                            ),
                            session_id=owners[0].id if len(owners) == 1 else None,
                        )
                    )

        # F5: project stalled >= project_stalled_seconds with pending work
        if _has_pending_work(curr_foto, pid, owned_prs):
            timestamps = [s.last_activity_at for s in project_sessions if not s.is_terminated]
            timestamps.extend(
                pr.updated_at for num, pr in open_prs.items() if num in owned_prs
            )
            last_move = max(timestamps)
            stalled_seconds = (curr_foto.captured_at - last_move).total_seconds()
            if stalled_seconds >= config.project_stalled_seconds:
                stalled_bucket = max(
                    0, int(stalled_seconds // config.project_stalled_seconds) - 1
                )
                last_move_str = format_utc_timestamp(last_move)
                emitted.append(
                    Hecho(
                        kind="F5_stalled_2h",
                        project_id=pid,
                        target="david",
                        orchestrator_id=orch.id,
                        fact_key=f"f5:{pid}:{last_move_str}:{stalled_bucket}",
                        detected_at=curr_foto.captured_at,
                        summary=(
                            f"project {pid} stalled for {int(stalled_seconds)}s "
                            f"with pending work"
                        ),
                    )
                )
                emitted.append(
                    Hecho(
                        kind="F5_stalled_2h",
                        project_id=pid,
                        target="orchestrator",
                        orchestrator_id=orch.id,
                        fact_key=f"f5o:{pid}:{last_move_str}:{stalled_bucket}",
                        detected_at=curr_foto.captured_at,
                        summary=(
                            "2 h sin avance: revisa trabajadores y sigue el plan "
                            f"(sin movimiento desde {last_move_str})"
                        ),
                    )
                )

    deduped: dict[str, Hecho] = {}
    for hecho in emitted:
        if hecho.fact_key not in deduped:
            deduped[hecho.fact_key] = hecho

    return Detection(
        hechos=tuple(
            sorted(
                deduped.values(),
                key=lambda h: (h.project_id, h.kind, h.fact_key),
            )
        ),
        held_ci_prs=frozenset(held),
    )
