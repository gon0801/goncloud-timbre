"""Pure F1-F5 fact detector operating exclusively on Foto snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from timbre.models import (
    DetectorConfig,
    Foto,
    Hecho,
    SessionSnapshot,
    format_utc_timestamp,
)

_F1_ACTION = (
    "Lee el último reporte: ao session get {session} --transcript 20. "
    "Si dejó un lote en segundo plano, pídele vigilarlo dentro del turno y "
    "reportar al acabar (no esperes sin turno). "
    "Si llegan reportes viejos, compáralos con el estado actual."
)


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
) -> Detection:
    """Detect facts and report which finished-CI PRs wait for their worker to settle."""
    project_ids = sorted(
        {project.id for project in curr_foto.projects}
        | {session.project_id for session in curr_foto.sessions}
    )

    emitted: list[Hecho] = []
    held: set[tuple[str, int]] = set()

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

        # F1: live idle worker whose last activity is strictly newer than the orchestrator's
        for session in project_sessions:
            if (
                session.role == "worker"
                and not session.is_terminated
                and session.activity == "idle"
                and session.last_activity_at > orch.last_activity_at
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
                                f"{session.id} quieto {int(idle_seconds)}s. "
                                + _F1_ACTION.format(session=session.id)
                            ),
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
