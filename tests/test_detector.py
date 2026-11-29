"""Behavior tests for timbre detector, Hecho serialization, 4 real stops, and detect CLI."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest

from timbre import (
    SCHEMA_VERSION,
    DetectorConfig,
    Foto,
    Hecho,
    PendingReport,
    ProjectInfo,
    PrSnapshot,
    ReviewSnapshot,
    SessionSnapshot,
    TurnSnapshot,
    detect,
    detect_with_held,
    parse_utc_timestamp,
)
from timbre.cli import EXIT_CLI_CONTRACT_ERROR, EXIT_DAEMON_OFFLINE, EXIT_OK, main
from timbre.dispatch import _plan_notices, fact_client_message_id
from timbre.lector import CmdResult
from timbre.models import KINDS


def _ts(raw: str) -> datetime:
    return parse_utc_timestamp(raw)


def _make_foto(
    captured_at: datetime,
    *,
    projects: tuple[ProjectInfo, ...] = (),
    sessions: tuple[SessionSnapshot, ...] = (),
    reviews: tuple[ReviewSnapshot, ...] = (),
    open_prs: tuple[PrSnapshot, ...] = (),
    pending_reports: tuple[PendingReport, ...] = (),
    machine: str = "macbook-pro",
    ao_version: str = "0.15.3",
) -> Foto:
    return Foto(
        schema_version=SCHEMA_VERSION,
        machine=machine,
        ao_version=ao_version,
        captured_at=captured_at,
        projects=projects,
        sessions=sessions,
        reviews=reviews,
        open_prs=open_prs,
        pending_reports=pending_reports,
    )


def _session(
    session_id: str,
    project_id: str,
    *,
    role: str = "worker",
    status: str = "idle",
    activity: str = "idle",
    is_terminated: bool = False,
    last_activity_at: datetime,
    updated_at: datetime | None = None,
    pr_numbers: tuple[int, ...] = (),
) -> SessionSnapshot:
    return SessionSnapshot(
        id=session_id,
        project_id=project_id,
        role=role,  # type: ignore[arg-type]
        status=status,
        activity=activity,  # type: ignore[arg-type]
        is_terminated=is_terminated,
        last_activity_at=last_activity_at,
        updated_at=last_activity_at if updated_at is None else updated_at,
        pr_numbers=pr_numbers,
    )


class TestFourRealStops(unittest.TestCase):
    """Replay the 4 measured production stops from TEMPORADA 01."""

    def test_real_stop_1_2026_11_22_094221z_merged_worker_idle(self) -> None:
        # 01:42 PST = 09:42:21Z: orbit-temporada-01-11 (status=merged, activity=idle)
        # vs orchestrator orbit-temporada-01-8 last active at 07:32:40Z.
        worker_ts = _ts("2026-11-22T09:42:21Z")
        orch_ts = _ts("2026-11-22T07:32:40Z")
        project = ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit")

        def build_foto(captured_at: datetime, *, current_orch_ts: datetime = orch_ts) -> Foto:
            return _make_foto(
                captured_at,
                projects=(project,),
                sessions=(
                    _session(
                        "orbit-temporada-01-8",
                        "orbit-temporada-01",
                        role="orchestrator",
                        status="idle",
                        activity="idle",
                        last_activity_at=current_orch_ts,
                    ),
                    _session(
                        "orbit-temporada-01-11",
                        "orbit-temporada-01",
                        role="worker",
                        status="merged",
                        activity="idle",
                        last_activity_at=worker_ts,
                    ),
                ),
            )

        # At +119s -> 0 hechos
        hechos_119 = detect(None, build_foto(worker_ts + timedelta(seconds=119)))
        self.assertEqual(hechos_119, ())

        # At +120s -> 1 F1_worker_idle
        hechos_120 = detect(None, build_foto(worker_ts + timedelta(seconds=120)))
        self.assertEqual(len(hechos_120), 1)
        fact = hechos_120[0]
        self.assertEqual(fact.kind, "F1_worker_idle")
        self.assertEqual(fact.project_id, "orbit-temporada-01")
        self.assertEqual(fact.target, "orchestrator")
        self.assertEqual(fact.orchestrator_id, "orbit-temporada-01-8")
        self.assertEqual(
            fact.fact_key,
            "f1:orbit-temporada-01:orbit-temporada-01-11:2026-11-22T09:42:21Z",
        )
        self.assertEqual(
            fact.summary,
            "120s sin actividad. "
            "Lee el último reporte: ao session get orbit-temporada-01-11 "
            "--transcript 20. "
            "Si dejó un lote en segundo plano, pídele vigilarlo dentro del turno y "
            "reportar al acabar (no esperes sin turno). "
            "Si llegan reportes viejos, compáralos con el estado actual.",
        )
        self.assertEqual(fact.session_id, "orbit-temporada-01-11")

        # Simulate worst-case 60s tick alignment (+59s, +119s, +179s): detects by <= 179s
        tick_59 = detect(None, build_foto(worker_ts + timedelta(seconds=59)))
        tick_119 = detect(None, build_foto(worker_ts + timedelta(seconds=119)))
        tick_179 = detect(None, build_foto(worker_ts + timedelta(seconds=179)))
        tick_239 = detect(None, build_foto(worker_ts + timedelta(seconds=239)))
        self.assertEqual(tick_59, ())
        self.assertEqual(tick_119, ())
        self.assertEqual(len(tick_179), 1)
        self.assertEqual(len(tick_239), 1)
        # Identical fact_key across repeated ticks
        self.assertEqual(tick_179[0].fact_key, fact.fact_key)
        self.assertEqual(tick_239[0].fact_key, fact.fact_key)

        # Once orchestrator moves past 09:42:21Z -> 0 hechos
        after_orch_moves = detect(
            None,
            build_foto(
                worker_ts + timedelta(seconds=300),
                current_orch_ts=worker_ts + timedelta(seconds=1),
            ),
        )
        self.assertEqual(after_orch_moves, ())

    def test_real_stop_2_2026_11_22_175544z_worker_idle_before_161s_manual(self) -> None:
        worker_ts = _ts("2026-11-22T17:55:44Z")
        orch_ts = _ts("2026-11-22T17:54:19Z")
        foto_119 = _make_foto(
            worker_ts + timedelta(seconds=119),
            projects=(ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit"),),
            sessions=(
                _session(
                    "orbit-temporada-01-8",
                    "orbit-temporada-01",
                    role="orchestrator",
                    last_activity_at=orch_ts,
                ),
                _session(
                    "orbit-temporada-01-12",
                    "orbit-temporada-01",
                    role="worker",
                    status="idle",
                    activity="idle",
                    last_activity_at=worker_ts,
                ),
            ),
        )
        self.assertEqual(detect(None, foto_119), ())

        foto_120 = _make_foto(
            worker_ts + timedelta(seconds=120),
            projects=foto_119.projects,
            sessions=foto_119.sessions,
        )
        hechos = detect(None, foto_120)
        self.assertEqual(len(hechos), 1)
        self.assertEqual(hechos[0].kind, "F1_worker_idle")
        self.assertEqual(hechos[0].target, "orchestrator")
        self.assertEqual(hechos[0].orchestrator_id, "orbit-temporada-01-8")
        self.assertEqual(
            hechos[0].fact_key,
            "f1:orbit-temporada-01:orbit-temporada-01-12:2026-11-22T17:55:44Z",
        )

    def test_real_stop_3_2026_11_22_182459z_worker_idle(self) -> None:
        worker_ts = _ts("2026-11-22T18:24:59Z")
        orch_ts = _ts("2026-11-22T17:58:25Z")
        sessions = (
            _session(
                "orbit-temporada-01-8",
                "orbit-temporada-01",
                role="orchestrator",
                last_activity_at=orch_ts,
            ),
            _session(
                "orbit-temporada-01-12",
                "orbit-temporada-01",
                role="worker",
                status="idle",
                activity="idle",
                last_activity_at=worker_ts,
            ),
        )
        projects = (ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit"),)

        self.assertEqual(
            detect(None, _make_foto(worker_ts + timedelta(seconds=119), projects=projects, sessions=sessions)),
            (),
        )
        hechos = detect(
            None,
            _make_foto(worker_ts + timedelta(seconds=120), projects=projects, sessions=sessions),
        )
        self.assertEqual(len(hechos), 1)
        self.assertEqual(hechos[0].kind, "F1_worker_idle")
        self.assertEqual(
            hechos[0].fact_key,
            "f1:orbit-temporada-01:orbit-temporada-01-12:2026-11-22T18:24:59Z",
        )

    def test_real_stop_4_2026_11_22_062649z_pr712_approved_immediately(self) -> None:
        # 22:26 PST = 06:26:49Z: PR #712 approved on head 2a68493476da444b43054da2e8d7a50125c0eb61
        # with ci_state="passing", worker last_activity_at 05:26:39Z <= orch 06:23:32Z.
        head_sha = "2a68493476da444b43054da2e8d7a50125c0eb61"
        approved_ts = _ts("2026-11-22T06:26:49Z")
        orch_ts = _ts("2026-11-22T06:23:32Z")
        worker_ts = _ts("2026-11-22T05:26:39Z")

        projects = (ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit"),)
        sessions = (
            _session(
                "orbit-temporada-01-8",
                "orbit-temporada-01",
                role="orchestrator",
                last_activity_at=orch_ts,
            ),
            _session(
                "orbit-temporada-01-10",
                "orbit-temporada-01",
                role="worker",
                status="pr_open",
                activity="idle",
                last_activity_at=worker_ts,
                pr_numbers=(712,),
            ),
        )
        review = ReviewSnapshot(
            session_id="orbit-temporada-01-10",
            project_id="orbit-temporada-01",
            pr_number=712,
            target_sha=head_sha,
            run_id="run-712-approved",
            status="complete",
            verdict="approved",
            created_at=approved_ts,
        )
        pr = PrSnapshot(
            project_id="orbit-temporada-01",
            number=712,
            state="OPEN",
            head_sha=head_sha,
            ci_state="passing",
            updated_at=approved_ts,
        )

        # Emits ONLY 1 F2_pr_approved immediately (0s) and NO F1_worker_idle
        hechos = detect(
            None,
            _make_foto(
                approved_ts,
                projects=projects,
                sessions=sessions,
                reviews=(review,),
                open_prs=(pr,),
            ),
        )
        self.assertEqual(len(hechos), 1)
        self.assertEqual(hechos[0].kind, "F2_pr_approved")
        self.assertEqual(hechos[0].target, "orchestrator")
        self.assertEqual(hechos[0].orchestrator_id, "orbit-temporada-01-8")
        self.assertEqual(hechos[0].fact_key, f"f2a:orbit-temporada-01:pr712:{head_sha}")

        # ci_state="none" also qualifies for F2_pr_approved
        pr_none_ci = PrSnapshot(
            project_id="orbit-temporada-01",
            number=712,
            state="OPEN",
            head_sha=head_sha,
            ci_state="none",
            updated_at=approved_ts,
        )
        hechos_none = detect(
            None,
            _make_foto(
                approved_ts,
                projects=projects,
                sessions=sessions,
                reviews=(review,),
                open_prs=(pr_none_ci,),
            ),
        )
        self.assertEqual([h.kind for h in hechos_none], ["F2_pr_approved"])

        # Mismatched SHA does NOT emit F2_pr_approved
        stale_review = ReviewSnapshot(
            session_id="orbit-temporada-01-10",
            project_id="orbit-temporada-01",
            pr_number=712,
            target_sha="0000000000000000000000000000000000000000",
            run_id="run-712-old",
            status="complete",
            verdict="approved",
            created_at=approved_ts,
        )
        self.assertEqual(
            detect(
                None,
                _make_foto(
                    approved_ts,
                    projects=projects,
                    sessions=sessions,
                    reviews=(stale_review,),
                    open_prs=(pr,),
                ),
            ),
            (),
        )

        # Failing or pending CI does NOT emit F2_pr_approved
        for bad_ci in ("failing", "pending"):
            pr_bad_ci = PrSnapshot(
                project_id="orbit-temporada-01",
                number=712,
                state="OPEN",
                head_sha=head_sha,
                ci_state=bad_ci,  # type: ignore[arg-type]
                updated_at=approved_ts,
            )
            self.assertEqual(
                detect(
                    None,
                    _make_foto(
                        approved_ts,
                        projects=projects,
                        sessions=sessions,
                        reviews=(review,),
                        open_prs=(pr_bad_ci,),
                    ),
                ),
                (),
            )


class TestDetectorNegativesAndBoundaries(unittest.TestCase):
    def test_active_worker_emits_zero_hechos_even_after_10_min(self) -> None:
        orch_ts = _ts("2026-11-22T10:00:00Z")
        worker_ts = _ts("2026-11-22T10:05:00Z")
        foto = _make_foto(
            worker_ts + timedelta(minutes=10),
            projects=(ProjectInfo(id="proj-a", github_repo="gon0801/repo"),),
            sessions=(
                _session("proj-a-1", "proj-a", role="orchestrator", last_activity_at=orch_ts),
                _session(
                    "proj-a-2",
                    "proj-a",
                    role="worker",
                    status="working",
                    activity="active",
                    last_activity_at=worker_ts,
                ),
            ),
        )
        self.assertEqual(detect(None, foto), ())

    def test_finished_project_workers_older_than_orchestrator_emits_zero(self) -> None:
        orch_ts = _ts("2026-11-22T12:00:00Z")
        workers = tuple(
            _session(
                f"goncloud-orbit-{i}",
                "goncloud-orbit",
                role="worker",
                status="merged",
                activity="idle",
                last_activity_at=_ts(f"2026-11-22T11:{i}:00Z"),
            )
            for i in range(27, 32)
        )
        foto = _make_foto(
            _ts("2026-11-22T18:00:00Z"),
            projects=(ProjectInfo(id="goncloud-orbit", github_repo="gon0801/goncloud-Orbit"),),
            sessions=(
                _session(
                    "goncloud-orbit-1",
                    "goncloud-orbit",
                    role="orchestrator",
                    status="idle",
                    activity="idle",
                    last_activity_at=orch_ts,
                ),
                *workers,
            ),
        )
        self.assertEqual(detect(None, foto), ())

    def test_project_without_orchestrator_is_skipped(self) -> None:
        worker_ts = _ts("2026-11-22T10:00:00Z")
        foto = _make_foto(
            _ts("2026-11-22T15:00:00Z"),
            projects=(ProjectInfo(id="prueba-pacman-otsi-0e9", github_repo=None),),
            sessions=(
                _session(
                    "prueba-pacman-otsi-0e9-1",
                    "prueba-pacman-otsi-0e9",
                    role="worker",
                    status="idle",
                    activity="idle",
                    last_activity_at=worker_ts,
                ),
            ),
        )
        self.assertEqual(detect(None, foto), ())

    def test_f2_ci_done_transitions_and_non_transitions(self) -> None:
        t0 = _ts("2026-11-22T12:00:00Z")
        t1 = _ts("2026-11-22T12:05:00Z")
        sha = "abcdef1234567890"
        projects = (ProjectInfo(id="proj-ci", github_repo="gon0801/repo"),)
        sessions = (
            _session("proj-ci-1", "proj-ci", role="orchestrator", last_activity_at=t1),
            _session(
                "proj-ci-2",
                "proj-ci",
                role="worker",
                status="working",
                activity="idle",
                last_activity_at=t0,
                pr_numbers=(10, 11, 12),
            ),
        )

        prev_pending = _make_foto(
            t0,
            projects=projects,
            sessions=sessions,
            open_prs=(
                PrSnapshot("proj-ci", 10, "OPEN", sha, "pending", t0),
                PrSnapshot("proj-ci", 11, "OPEN", sha, "pending", t0),
                PrSnapshot("proj-ci", 12, "OPEN", sha, "passing", t0),
                # PR #99 is not owned by any session or review in proj-ci (e.g., opened on another machine)
                PrSnapshot("proj-ci", 99, "OPEN", sha, "pending", t0),
            ),
        )
        curr = _make_foto(
            t1,
            projects=projects,
            sessions=sessions,
            open_prs=(
                PrSnapshot("proj-ci", 10, "OPEN", sha, "passing", t1),
                PrSnapshot("proj-ci", 11, "OPEN", sha, "failing", t1),
                PrSnapshot("proj-ci", 12, "OPEN", sha, "passing", t1),
                PrSnapshot("proj-ci", 99, "OPEN", sha, "passing", t1),
            ),
        )

        # Without prev_foto -> no F2_ci_done
        self.assertEqual(detect(None, curr), ())

        # With prev_foto -> pending->passing and pending->failing emit, passing->passing does not
        hechos = detect(prev_pending, curr)
        self.assertEqual(len(hechos), 2)
        self.assertEqual([h.kind for h in hechos], ["F2_ci_done", "F2_ci_done"])
        self.assertEqual(
            [h.fact_key for h in hechos],
            [
                f"f2b:proj-ci:pr10:{sha}:passing",
                f"f2b:proj-ci:pr11:{sha}:failing",
            ],
        )
        self.assertTrue(all(h.target == "orchestrator" for h in hechos))
        self.assertTrue(all(h.session_id == "proj-ci-2" for h in hechos))

    def test_f2_ci_done_waits_until_the_owning_worker_settles(self) -> None:
        t0 = _ts("2026-11-22T12:00:00Z")
        projects = (ProjectInfo(id="proj-hold", github_repo="gon0801/repo"),)
        prev = _make_foto(
            t0,
            projects=projects,
            sessions=(
                _session("proj-hold-1", "proj-hold", role="orchestrator", last_activity_at=t0),
                _session(
                    "proj-hold-2",
                    "proj-hold",
                    role="worker",
                    status="pr_open",
                    activity="active",
                    last_activity_at=t0,
                    pr_numbers=(40,),
                ),
            ),
            open_prs=(PrSnapshot("proj-hold", 40, "OPEN", "sha40", "pending", t0),),
        )

        def at(seconds: int, activity: str) -> Foto:
            now = t0 + timedelta(seconds=seconds)
            return _make_foto(
                now,
                projects=projects,
                sessions=(
                    _session(
                        "proj-hold-1", "proj-hold", role="orchestrator", last_activity_at=t0
                    ),
                    _session(
                        "proj-hold-2",
                        "proj-hold",
                        role="worker",
                        status="pr_open",
                        activity=activity,
                        last_activity_at=t0,
                        pr_numbers=(40,),
                    ),
                ),
                open_prs=(PrSnapshot("proj-hold", 40, "OPEN", "sha40", "passing", now),),
            )

        active = detect_with_held(prev, at(60, "active"))
        self.assertEqual(active.hechos, ())
        self.assertEqual(active.held_ci_prs, frozenset({("proj-hold", 40)}))

        moving = detect_with_held(prev, at(119, "idle"))
        self.assertEqual(moving.hechos, ())
        self.assertEqual(moving.held_ci_prs, frozenset({("proj-hold", 40)}))

        settled = detect_with_held(prev, at(120, "idle"))
        self.assertEqual([h.kind for h in settled.hechos], ["F2_ci_done"])
        self.assertEqual(
            settled.hechos[0].fact_key, "f2b:proj-hold:pr40:sha40:passing"
        )
        self.assertEqual(settled.hechos[0].session_id, "proj-hold-2")
        self.assertEqual(settled.held_ci_prs, frozenset())

    def test_f2_pr_approved_is_not_held_by_an_active_worker(self) -> None:
        t0 = _ts("2026-11-22T12:00:00Z")
        foto = _make_foto(
            t0,
            projects=(ProjectInfo(id="proj-ok", github_repo="gon0801/repo"),),
            sessions=(
                _session("proj-ok-1", "proj-ok", role="orchestrator", last_activity_at=t0),
                _session(
                    "proj-ok-2",
                    "proj-ok",
                    role="worker",
                    status="pr_open",
                    activity="active",
                    last_activity_at=t0,
                    pr_numbers=(50,),
                ),
            ),
            reviews=(
                ReviewSnapshot(
                    "proj-ok-2", "proj-ok", 50, "sha50", "run-1", "complete", "approved", t0
                ),
            ),
            open_prs=(PrSnapshot("proj-ok", 50, "OPEN", "sha50", "passing", t0),),
        )

        self.assertEqual([h.kind for h in detect(None, foto)], ["F2_pr_approved"])

    def test_f2_ci_done_waits_for_a_worker_linked_only_by_its_review(self) -> None:
        t0 = _ts("2026-11-22T12:00:00Z")
        project = ProjectInfo(id="proj-rev", github_repo="gon0801/repo")
        sessions = (
            _session("proj-rev-1", "proj-rev", role="orchestrator", last_activity_at=t0),
            _session(
                "proj-rev-2",
                "proj-rev",
                role="worker",
                status="pr_open",
                activity="active",
                last_activity_at=t0,
                pr_numbers=(),
            ),
        )
        reviews = (
            ReviewSnapshot(
                "proj-rev-2", "proj-rev", 60, "sha60", "run-1", "complete", "changes_requested", t0
            ),
        )
        prev = _make_foto(
            t0,
            projects=(project,),
            sessions=sessions,
            reviews=reviews,
            open_prs=(PrSnapshot("proj-rev", 60, "OPEN", "sha60", "pending", t0),),
        )
        curr = _make_foto(
            t0 + timedelta(seconds=90),
            projects=(project,),
            sessions=sessions,
            reviews=reviews,
            open_prs=(PrSnapshot("proj-rev", 60, "OPEN", "sha60", "passing", t0),),
        )

        detection = detect_with_held(prev, curr)
        self.assertEqual(detection.hechos, ())
        self.assertEqual(detection.held_ci_prs, frozenset({("proj-rev", 60)}))

    def test_f3_review_cancelled_and_failed_open_vs_closed_pr(self) -> None:
        now = _ts("2026-11-22T12:10:00Z")
        projects = (ProjectInfo(id="proj-r", github_repo="gon0801/repo"),)
        sessions = (_session("proj-r-1", "proj-r", role="orchestrator", last_activity_at=now),)
        open_prs = (
            PrSnapshot("proj-r", 20, "OPEN", "sha20", "passing", now),
            PrSnapshot("proj-r", 21, "OPEN", "sha21", "passing", now),
            PrSnapshot("proj-r", 22, "MERGED", "sha22", "passing", now),
        )
        reviews = (
            ReviewSnapshot("proj-r-2", "proj-r", 20, "sha20", "run-cancel", "cancelled", "", now),
            ReviewSnapshot("proj-r-2", "proj-r", 21, "sha21", "run-fail", "failed", "", now),
            ReviewSnapshot("proj-r-2", "proj-r", 22, "sha22", "run-merged", "cancelled", "", now),
            ReviewSnapshot("proj-r-2", "proj-r", 23, "sha23", "run-closed", "failed", "", now),
        )
        hechos = detect(
            None,
            _make_foto(now, projects=projects, sessions=sessions, reviews=reviews, open_prs=open_prs),
        )
        self.assertEqual(len(hechos), 2)
        self.assertEqual([h.kind for h in hechos], ["F3_review_cancelled", "F3_review_cancelled"])
        self.assertEqual(
            [h.fact_key for h in hechos],
            [
                "f3a:proj-r:pr20:run-cancel",
                "f3a:proj-r:pr21:run-fail",
            ],
        )

    def test_f3_review_stalled_boundary_2699_vs_2700(self) -> None:
        created = _ts("2026-11-22T12:00:00Z")
        projects = (ProjectInfo(id="proj-s", github_repo="gon0801/repo"),)

        def run_at(delta_sec: int, status: str) -> tuple[Hecho, ...]:
            now = created + timedelta(seconds=delta_sec)
            return detect(
                None,
                _make_foto(
                    now,
                    projects=projects,
                    sessions=(
                        _session("proj-s-1", "proj-s", role="orchestrator", last_activity_at=now),
                    ),
                    reviews=(
                        ReviewSnapshot(
                            "proj-s-2",
                            "proj-s",
                            30,
                            "sha30",
                            f"run-{status}",
                            status,  # type: ignore[arg-type]
                            "",
                            created,
                        ),
                    ),
                    open_prs=(PrSnapshot("proj-s", 30, "OPEN", "sha30", "passing", now),),
                ),
            )

        for status in ("running", "pending"):
            self.assertEqual(run_at(2699, status), ())
            hechos = run_at(2700, status)
            self.assertEqual(len(hechos), 1)
            self.assertEqual(hechos[0].kind, "F3_review_stalled")
            self.assertEqual(hechos[0].target, "orchestrator")
            self.assertEqual(hechos[0].fact_key, f"f3b:proj-s:pr30:run-{status}")

    def test_f4_orch_terminated_cases(self) -> None:
        now = _ts("2026-11-22T14:00:00Z")
        term_ts = _ts("2026-11-22T13:50:00Z")
        projects = (ProjectInfo(id="proj-f4", github_repo="gon0801/repo"),)
        dead_orch = _session(
            "proj-f4-1",
            "proj-f4",
            role="orchestrator",
            status="terminated",
            activity="exited",
            is_terminated=True,
            last_activity_at=term_ts,
            updated_at=term_ts,
        )

        # Case 1: terminated orchestrator + owned open PR -> F4_orch_terminated for david
        dead_worker_pr = _session(
            "proj-f4-2",
            "proj-f4",
            role="worker",
            status="terminated",
            activity="exited",
            is_terminated=True,
            last_activity_at=term_ts,
            updated_at=term_ts,
            pr_numbers=(40,),
        )
        hechos_pr = detect(
            None,
            _make_foto(
                now,
                projects=projects,
                sessions=(dead_orch, dead_worker_pr),
                open_prs=(PrSnapshot("proj-f4", 40, "OPEN", "sha40", "passing", term_ts),),
            ),
        )
        self.assertEqual(len(hechos_pr), 1)
        self.assertEqual(hechos_pr[0].kind, "F4_orch_terminated")
        self.assertEqual(hechos_pr[0].target, "david")
        self.assertEqual(hechos_pr[0].orchestrator_id, "proj-f4-1")
        self.assertEqual(
            hechos_pr[0].fact_key,
            "f4:proj-f4:proj-f4-1:2026-11-22T13:50:00Z",
        )

        # Case 2: terminated orchestrator + live non-merged worker -> F4_orch_terminated
        hechos_worker = detect(
            None,
            _make_foto(
                now,
                projects=projects,
                sessions=(
                    dead_orch,
                    _session(
                        "proj-f4-2",
                        "proj-f4",
                        role="worker",
                        status="working",
                        activity="active",
                        is_terminated=False,
                        last_activity_at=now,
                    ),
                ),
            ),
        )
        self.assertEqual([h.kind for h in hechos_worker], ["F4_orch_terminated"])

        # Case 3: all work done (no open PR, worker is merged or terminated) -> 0 hechos
        hechos_done = detect(
            None,
            _make_foto(
                now,
                projects=projects,
                sessions=(
                    dead_orch,
                    _session(
                        "proj-f4-2",
                        "proj-f4",
                        role="worker",
                        status="merged",
                        activity="idle",
                        is_terminated=False,
                        last_activity_at=now,
                    ),
                    _session(
                        "proj-f4-3",
                        "proj-f4",
                        role="worker",
                        status="working",
                        activity="exited",
                        is_terminated=True,
                        last_activity_at=now,
                    ),
                ),
            ),
        )
        self.assertEqual(hechos_done, ())

        # Case 4: newer live orchestrator exists -> NO F4_orch_terminated
        live_orch = _session(
            "proj-f4-8",
            "proj-f4",
            role="orchestrator",
            status="idle",
            activity="idle",
            is_terminated=False,
            last_activity_at=now,
            updated_at=now,
        )
        hechos_live = detect(
            None,
            _make_foto(
                now,
                projects=projects,
                sessions=(dead_orch, live_orch),
                open_prs=(PrSnapshot("proj-f4", 40, "OPEN", "sha40", "passing", now),),
            ),
        )
        self.assertEqual(hechos_live, ())

    def test_f5_stalled_2h_boundary_and_pending_work(self) -> None:
        orch_ts = _ts("2026-11-22T10:00:00Z")
        pr_ts = _ts("2026-11-22T10:30:00Z")  # latest move is PR updated_at
        projects = (ProjectInfo(id="proj-f5", github_repo="gon0801/repo"),)
        sessions = (
            _session(
                "proj-f5-1",
                "proj-f5",
                role="orchestrator",
                last_activity_at=orch_ts,
                pr_numbers=(50,),
            ),
        )
        open_prs = (PrSnapshot("proj-f5", 50, "OPEN", "sha50", "passing", pr_ts),)

        # At last_move + 7199s -> 0 hechos
        self.assertEqual(
            detect(
                None,
                _make_foto(
                    pr_ts + timedelta(seconds=7199),
                    projects=projects,
                    sessions=sessions,
                    open_prs=open_prs,
                ),
            ),
            (),
        )

        # At last_move + 7200s -> F5 for David and for the orchestrator
        hechos = detect(
            None,
            _make_foto(
                pr_ts + timedelta(seconds=7200),
                projects=projects,
                sessions=sessions,
                open_prs=open_prs,
            ),
        )
        self.assertEqual(len(hechos), 2)
        self.assertEqual([h.kind for h in hechos], ["F5_stalled_2h", "F5_stalled_2h"])
        self.assertEqual([h.target for h in hechos], ["david", "orchestrator"])
        self.assertEqual(
            [h.fact_key for h in hechos],
            [
                "f5:proj-f5:2026-11-22T10:30:00Z:0",
                "f5o:proj-f5:2026-11-22T10:30:00Z:0",
            ],
        )
        self.assertTrue(all(h.orchestrator_id == "proj-f5-1" for h in hechos))
        self.assertIn("revisa trabajadores y sigue el plan", hechos[1].summary)

        # At last_move + 4h the F5 pair repeats in a new 2h bucket
        hechos_4h = detect(
            None,
            _make_foto(
                pr_ts + timedelta(hours=4),
                projects=projects,
                sessions=sessions,
                open_prs=open_prs,
            ),
        )
        self.assertEqual(len(hechos_4h), 2)
        self.assertEqual(
            [h.fact_key for h in hechos_4h],
            [
                "f5:proj-f5:2026-11-22T10:30:00Z:1",
                "f5o:proj-f5:2026-11-22T10:30:00Z:1",
            ],
        )

        # Without pending work -> 0 hechos even after 5 hours
        self.assertEqual(
            detect(
                None,
                _make_foto(
                    orch_ts + timedelta(hours=5),
                    projects=projects,
                    sessions=sessions,
                    open_prs=(),
                ),
            ),
            (),
        )

    def test_f4_ignores_open_pr_not_owned_by_this_machine(self) -> None:
        now = _ts("2026-11-22T14:00:00Z")
        term_ts = _ts("2026-11-22T13:50:00Z")
        projects = (ProjectInfo(id="goncloud-orbit", github_repo="gon0801/goncloud-Orbit"),)
        dead_orch = _session(
            "goncloud-orbit-1",
            "goncloud-orbit",
            role="orchestrator",
            status="terminated",
            activity="exited",
            is_terminated=True,
            last_activity_at=term_ts,
            updated_at=term_ts,
        )
        dead_worker = _session(
            "goncloud-orbit-2",
            "goncloud-orbit",
            role="worker",
            status="merged",
            activity="exited",
            is_terminated=True,
            last_activity_at=term_ts,
            updated_at=term_ts,
            pr_numbers=(738,),
        )
        # PR #744 was opened on another machine (or manually) and is not owned by any local session/review
        hechos = detect(
            None,
            _make_foto(
                now,
                projects=projects,
                sessions=(dead_orch, dead_worker),
                open_prs=(
                    PrSnapshot("goncloud-orbit", 744, "OPEN", "sha744", "passing", now),
                ),
            ),
        )
        self.assertEqual(hechos, ())

    def test_f4_triggers_when_owned_pr_remains_open(self) -> None:
        now = _ts("2026-11-22T14:00:00Z")
        term_ts = _ts("2026-11-22T13:50:00Z")
        projects = (ProjectInfo(id="goncloud-orbit", github_repo="gon0801/goncloud-Orbit"),)
        dead_orch = _session(
            "goncloud-orbit-1",
            "goncloud-orbit",
            role="orchestrator",
            status="terminated",
            activity="exited",
            is_terminated=True,
            last_activity_at=term_ts,
            updated_at=term_ts,
        )
        dead_worker = _session(
            "goncloud-orbit-2",
            "goncloud-orbit",
            role="worker",
            status="terminated",
            activity="exited",
            is_terminated=True,
            last_activity_at=term_ts,
            updated_at=term_ts,
            pr_numbers=(741,),
        )
        hechos = detect(
            None,
            _make_foto(
                now,
                projects=projects,
                sessions=(dead_orch, dead_worker),
                open_prs=(
                    PrSnapshot("goncloud-orbit", 741, "OPEN", "sha741", "passing", term_ts),
                ),
            ),
        )
        self.assertEqual([h.kind for h in hechos], ["F4_orch_terminated"])

    def test_f5_ignores_foreign_open_pr_and_its_timestamp(self) -> None:
        orch_ts = _ts("2026-11-22T10:00:00Z")
        owned_pr_ts = _ts("2026-11-22T10:30:00Z")
        foreign_pr_ts = _ts("2026-11-22T12:25:00Z")
        now = _ts("2026-11-22T12:30:00Z")
        projects = (ProjectInfo(id="goncloud-orbit", github_repo="gon0801/goncloud-Orbit"),)

        # Case 1: live idle orchestrator with no local pending work + foreign open PR -> no F5
        idle_only = (
            _session("goncloud-orbit-1", "goncloud-orbit", role="orchestrator", last_activity_at=orch_ts),
        )
        self.assertEqual(
            detect(
                None,
                _make_foto(
                    now,
                    projects=projects,
                    sessions=idle_only,
                    open_prs=(
                        PrSnapshot("goncloud-orbit", 744, "OPEN", "sha744", "passing", owned_pr_ts),
                    ),
                ),
            ),
            (),
        )

        # Case 2: owned PR stalled >=2h while foreign PR updated 5m ago -> still emits F5 anchored on owned PR
        sessions_with_owned = (
            _session("goncloud-orbit-1", "goncloud-orbit", role="orchestrator", last_activity_at=orch_ts),
            _session(
                "goncloud-orbit-2",
                "goncloud-orbit",
                role="worker",
                status="terminated",
                activity="exited",
                is_terminated=True,
                last_activity_at=owned_pr_ts,
                pr_numbers=(741,),
            ),
        )
        hechos = detect(
            None,
            _make_foto(
                now,
                projects=projects,
                sessions=sessions_with_owned,
                open_prs=(
                    PrSnapshot("goncloud-orbit", 741, "OPEN", "sha741", "passing", owned_pr_ts),
                    PrSnapshot("goncloud-orbit", 744, "OPEN", "sha744", "passing", foreign_pr_ts),
                ),
            ),
        )
        self.assertEqual(len(hechos), 2)
        self.assertEqual(hechos[0].kind, "F5_stalled_2h")
        self.assertEqual(hechos[0].target, "david")
        self.assertEqual(hechos[0].fact_key, "f5:goncloud-orbit:2026-11-22T10:30:00Z:0")
        self.assertEqual(hechos[1].target, "orchestrator")
        self.assertEqual(hechos[1].fact_key, "f5o:goncloud-orbit:2026-11-22T10:30:00Z:0")

    def test_f2_pr_approved_blocked_when_ci_state_unknown(self) -> None:
        now = _ts("2026-11-22T12:00:00Z")
        head_sha = "abcdef1234567890"
        foto = _make_foto(
            now,
            projects=(ProjectInfo(id="proj-u", github_repo="gon0801/repo"),),
            sessions=(_session("proj-u-1", "proj-u", role="orchestrator", last_activity_at=now),),
            reviews=(
                ReviewSnapshot(
                    "proj-u-2", "proj-u", 77, head_sha, "run-77", "complete", "approved", now
                ),
            ),
            open_prs=(
                PrSnapshot("proj-u", 77, "OPEN", head_sha, "unknown", now),  # type: ignore[arg-type]
            ),
        )
        # Round-trip serialization must accept ci_state="unknown"
        self.assertEqual(Foto.from_dict(foto.to_dict()), foto)
        self.assertEqual(detect(None, foto), ())

    def test_f3_ignores_cancelled_and_stalled_reviews_on_obsolete_target_sha(self) -> None:
        now = _ts("2026-11-22T13:00:00Z")
        old_sha = "1111111111111111"
        new_sha = "2222222222222222"
        foto = _make_foto(
            now,
            projects=(ProjectInfo(id="proj-sha", github_repo="gon0801/repo"),),
            sessions=(
                _session("proj-sha-1", "proj-sha", role="orchestrator", last_activity_at=now),
            ),
            reviews=(
                ReviewSnapshot(
                    "proj-sha-2",
                    "proj-sha",
                    88,
                    old_sha,
                    "run-old-cancelled",
                    "cancelled",
                    "",
                    now - timedelta(minutes=70),
                ),
                ReviewSnapshot(
                    "proj-sha-2",
                    "proj-sha",
                    88,
                    old_sha,
                    "run-old-stalled",
                    "running",
                    "",
                    now - timedelta(minutes=60),
                ),
                ReviewSnapshot(
                    "proj-sha-2",
                    "proj-sha",
                    88,
                    new_sha,
                    "run-new-approved",
                    "complete",
                    "approved",
                    now - timedelta(minutes=2),
                ),
            ),
            open_prs=(PrSnapshot("proj-sha", 88, "OPEN", new_sha, "passing", now),),
        )
        hechos = detect(None, foto)
        self.assertEqual([h.kind for h in hechos], ["F2_pr_approved"])
        self.assertEqual(hechos[0].fact_key, f"f2a:proj-sha:pr88:{new_sha}")


class TestHechoSerializationAndDetectCli(unittest.TestCase):
    def test_hecho_round_trip_and_validation(self) -> None:
        hecho = Hecho(
            kind="F1_worker_idle",
            project_id="orbit-temporada-01",
            target="orchestrator",
            orchestrator_id="orbit-temporada-01-8",
            fact_key="f1:orbit-temporada-01:orbit-temporada-01-11:2026-11-22T09:42:21Z",
            detected_at=_ts("2026-11-22T09:44:21Z"),
            summary="worker orbit-temporada-01-11 idle for 120s",
        )
        raw = hecho.to_dict()
        self.assertTrue(raw["detected_at"].endswith("Z"))
        self.assertEqual(Hecho.from_dict(raw), hecho)

        bad_kind = dict(raw, kind="F9_unknown")
        with self.assertRaises(ValueError):
            Hecho.from_dict(bad_kind)

        bad_target = dict(raw, target="nobody")
        with self.assertRaises(ValueError):
            Hecho.from_dict(bad_target)

    def test_cli_detect_from_foto_and_prev_foto_json_and_human(self) -> None:
        t0 = _ts("2026-11-22T12:00:00Z")
        t1 = _ts("2026-11-22T12:03:00Z")
        sha = "2a68493476da444b43054da2e8d7a50125c0eb61"
        projects = (ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit"),)
        prev_foto = _make_foto(
            t0,
            projects=projects,
            sessions=(
                _session("orbit-temporada-01-8", "orbit-temporada-01", role="orchestrator", last_activity_at=t0),
                _session(
                    "orbit-temporada-01-11",
                    "orbit-temporada-01",
                    role="worker",
                    activity="active",
                    last_activity_at=t0,
                    pr_numbers=(712,),
                ),
            ),
            open_prs=(PrSnapshot("orbit-temporada-01", 712, "OPEN", sha, "pending", t0),),
        )
        curr_foto = _make_foto(
            t1,
            projects=projects,
            sessions=(
                _session("orbit-temporada-01-8", "orbit-temporada-01", role="orchestrator", last_activity_at=t0),
                _session(
                    "orbit-temporada-01-11",
                    "orbit-temporada-01",
                    role="worker",
                    status="merged",
                    activity="idle",
                    last_activity_at=_ts("2026-11-22T12:00:30Z"),
                    pr_numbers=(712,),
                ),
            ),
            open_prs=(PrSnapshot("orbit-temporada-01", 712, "OPEN", sha, "passing", t1),),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            prev_path = Path(tmpdir) / "prev.json"
            curr_path = Path(tmpdir) / "curr.json"
            prev_path.write_text(json.dumps(prev_foto.to_dict()), encoding="utf-8")
            curr_path.write_text(json.dumps(curr_foto.to_dict()), encoding="utf-8")

            buf_json = io.StringIO()
            rc = main(
                [
                    "detect",
                    "--json",
                    "--foto",
                    str(curr_path),
                    "--prev-foto",
                    str(prev_path),
                    "--idle-seconds",
                    "120",
                ],
                stdout=buf_json,
            )
            self.assertEqual(rc, EXIT_OK)
            payload = json.loads(buf_json.getvalue())
            self.assertEqual(payload["captured_at"], "2026-11-22T12:03:00Z")
            self.assertEqual(payload["machine"], "macbook-pro")
            self.assertEqual(payload["ao_version"], "0.15.3")
            kinds = [h["kind"] for h in payload["hechos"]]
            self.assertEqual(kinds, ["F1_worker_idle", "F2_ci_done"])
            # Every serialized hecho round-trips cleanly
            for item in payload["hechos"]:
                self.assertEqual(Hecho.from_dict(item).to_dict(), item)

            # Higher idle threshold filters out F1_worker_idle
            buf_high = io.StringIO()
            rc_high = main(
                [
                    "detect",
                    "--json",
                    "--foto",
                    str(curr_path),
                    "--idle-seconds",
                    "200",
                ],
                stdout=buf_high,
            )
            self.assertEqual(rc_high, EXIT_OK)
            self.assertEqual(json.loads(buf_high.getvalue())["hechos"], [])

            # Human output
            buf_human = io.StringIO()
            rc_human = main(
                ["detect", "--foto", str(curr_path), "--prev-foto", str(prev_path)],
                stdout=buf_human,
            )
            self.assertEqual(rc_human, EXIT_OK)
            out_text = buf_human.getvalue()
            self.assertIn("hechos=2", out_text)
            self.assertIn("F1_worker_idle", out_text)
            self.assertIn("F2_ci_done", out_text)

    def test_cli_detect_live_propagates_daemon_offline_and_contract_error(self) -> None:
        def offline_runner(cmd: list[str], timeout: float) -> CmdResult:
            return CmdResult(returncode=1, stdout="", stderr="connection refused")

        buf_off = io.StringIO()
        rc_off = main(["detect", "--json"], runner=offline_runner, ao_bin="/bin/ao", stdout=buf_off)
        self.assertEqual(rc_off, EXIT_DAEMON_OFFLINE)
        self.assertEqual(json.loads(buf_off.getvalue())["status"], "daemon_offline")

        def bad_contract_runner(cmd: list[str], timeout: float) -> CmdResult:
            if cmd[1] == "status":
                return CmdResult(returncode=0, stdout='{"state": "ready"}', stderr="")
            if cmd[1] == "--version":
                return CmdResult(returncode=0, stdout="ao version 0.15.3", stderr="")
            return CmdResult(returncode=0, stdout='{"wrong": []}', stderr="")

        buf_err = io.StringIO()
        rc_err = main(
            ["detect", "--json"],
            runner=bad_contract_runner,
            ao_bin="/bin/ao",
            stdout=buf_err,
        )
        self.assertEqual(rc_err, EXIT_CLI_CONTRACT_ERROR)
        self.assertEqual(json.loads(buf_err.getvalue())["status"], "cli_contract_error")


class TestHungTurnAndCutTurn(unittest.TestCase):
    """The real 2026-11-24 stop: goncloud-orbit-35 kept an open turn for 61 min."""

    HUNG_PROGRESS_AT = _ts("2026-11-24T00:47:40Z")
    CAPTURED_AT = _ts("2026-11-24T00:58:00Z")
    CUT_ERROR = (
        'ACP session/prompt: {"code":-32603,"message":"provider stopped responding: '
        'no ACP output for 15m0s; failing the stalled prompt","data":{"providerData":'
        '{"ao.promptStalled":true}}}'
    )

    def _progress(self, at: datetime):
        from timbre.models import ProgressSnapshot

        return ProgressSnapshot(last_entry_at=at, last_step="command: (redacted)", turn_id="t-1")

    def _open_turn(self, started_at: datetime):
        from timbre.models import TurnSnapshot

        return TurnSnapshot(id="t-1", state="running", started_at=started_at, completed_at=None, error=None)

    def _pair(self, *, worker_activity: str = "active", progress_at: datetime | None = None, open_turn: bool = True):
        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T00:46:00Z"),
        )
        worker = replace(
            _session(
                "goncloud-orbit-35",
                "goncloud-orbit",
                status="working",
                activity=worker_activity,
                last_activity_at=self.HUNG_PROGRESS_AT,
            ),
            progress=self._progress(progress_at or self.HUNG_PROGRESS_AT),
            open_turn=self._open_turn(_ts("2026-11-24T00:02:08Z")) if open_turn else None,
        )
        return orch, worker

    def _detect(self, worker: SessionSnapshot, orch: SessionSnapshot, captured_at: datetime):
        foto = _make_foto(
            captured_at,
            projects=(ProjectInfo(id="goncloud-orbit", github_repo=None),),
            sessions=(orch, worker),
        )
        return detect(None, foto)

    def test_open_turn_with_no_new_entry_is_hung_after_the_threshold(self) -> None:
        orch, worker = self._pair()
        hechos = self._detect(worker, orch, self.CAPTURED_AT)
        kinds = [h.kind for h in hechos]
        self.assertEqual(kinds, ["F6_worker_hung"])
        hecho = hechos[0]
        self.assertEqual(hecho.project_id, "goncloud-orbit")
        self.assertEqual(hecho.target, "orchestrator")
        self.assertEqual(hecho.orchestrator_id, "goncloud-orbit-32")
        self.assertEqual(
            hecho.fact_key, "f6:goncloud-orbit:goncloud-orbit-35:2026-11-24T00:47:40Z"
        )
        self.assertIn("goncloud-orbit-35", hecho.summary)
        self.assertIn("620s", hecho.summary)
        self.assertIn("2026-11-24T00:47:40Z", hecho.summary)
        self.assertIn("command: (redacted)", hecho.summary)
        self.assertIn("ao session get goncloud-orbit-35 --transcript 60", hecho.summary)
        self.assertIn("sin cambiar de modelo", hecho.summary)

    def test_active_worker_with_fresh_entries_stays_quiet(self) -> None:
        orch, worker = self._pair(progress_at=_ts("2026-11-24T00:57:30Z"))
        self.assertEqual(self._detect(worker, orch, self.CAPTURED_AT), ())

    def test_threshold_is_configurable(self) -> None:
        orch, worker = self._pair(progress_at=_ts("2026-11-24T00:55:00Z"))
        foto = _make_foto(
            self.CAPTURED_AT,
            projects=(ProjectInfo(id="goncloud-orbit", github_repo=None),),
            sessions=(orch, worker),
        )
        self.assertEqual(detect(None, foto), ())
        hechos = detect(
            None, foto, config=DetectorConfig(worker_stall_seconds=60)
        )
        self.assertEqual([h.kind for h in hechos], ["F6_worker_hung"])

    def test_each_stop_point_gets_its_own_key(self) -> None:
        orch, worker = self._pair()
        first = self._detect(worker, orch, self.CAPTURED_AT)
        second = self._detect(worker, orch, _ts("2026-11-24T00:59:00Z"))
        self.assertEqual(first[0].fact_key, second[0].fact_key)
        orch2, resumed = self._pair(progress_at=_ts("2026-11-24T00:58:30Z"))
        third = self._detect(resumed, orch2, _ts("2026-11-24T01:20:00Z"))
        self.assertEqual([h.kind for h in third], ["F6_worker_hung"])
        self.assertNotEqual(third[0].fact_key, first[0].fact_key)

    def test_idle_worker_without_open_turn_keeps_f1_alone(self) -> None:
        orch, worker = self._pair(worker_activity="idle", open_turn=False)
        hechos = self._detect(worker, orch, self.CAPTURED_AT)
        self.assertEqual([h.kind for h in hechos], ["F1_worker_idle"])

    def test_waiting_input_worker_is_a_persons_turn_not_a_hung_one(self) -> None:
        orch, worker = self._pair(worker_activity="waiting_input")
        self.assertEqual(self._detect(worker, orch, self.CAPTURED_AT), ())

    def test_merged_worker_is_not_hung(self) -> None:
        orch, worker = self._pair()
        worker = replace(worker, status="merged")
        self.assertEqual(self._detect(worker, orch, self.CAPTURED_AT), ())

    def test_a_resumed_worker_is_not_hung_on_its_first_tick(self) -> None:
        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T09:59:00Z"),
        )
        worker = replace(
            _session(
                "goncloud-orbit-35",
                "goncloud-orbit",
                status="working",
                activity="active",
                last_activity_at=_ts("2026-11-24T09:59:00Z"),
            ),
            # Last output belongs to a turn from the day before.
            progress=self._progress(_ts("2026-11-23T18:12:11Z")),
            open_turn=self._open_turn(_ts("2026-11-24T09:58:00Z")),
        )
        self.assertEqual(self._detect(worker, orch, _ts("2026-11-24T10:00:00Z")), ())

    def test_a_first_turn_that_never_produces_output_is_hung(self) -> None:
        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T09:59:00Z"),
        )
        worker = replace(
            _session(
                "goncloud-orbit-35",
                "goncloud-orbit",
                status="working",
                activity="active",
                last_activity_at=_ts("2026-11-24T10:10:00Z"),
            ),
            progress=None,
            open_turn=self._open_turn(_ts("2026-11-24T10:00:00Z")),
        )
        hechos = self._detect(worker, orch, _ts("2026-11-24T10:11:00Z"))
        self.assertEqual([h.kind for h in hechos], ["F6_worker_hung"])
        self.assertIn("empezó el turno 2026-11-24T10:00:00Z", hechos[0].summary)
        self.assertIn("ninguna salida desde que empezó el turno", hechos[0].summary)
        self.assertEqual(
            hechos[0].fact_key, "f6:goncloud-orbit:goncloud-orbit-35:2026-11-24T10:00:00Z"
        )

    def test_cut_turn_wakes_the_coordinator_once_and_replaces_f1(self) -> None:
        from timbre.models import TurnSnapshot

        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T01:20:00Z"),
        )
        cut_turn = TurnSnapshot(
            id="e37336fe-66cb-46b7-b29a-c080e614b326",
            state="failed",
            started_at=_ts("2026-11-24T00:02:08Z"),
            completed_at=_ts("2026-11-24T01:03:06Z"),
            error=self.CUT_ERROR,
        )
        worker = SessionSnapshot(
            id="goncloud-orbit-35",
            project_id="goncloud-orbit",
            role="worker",
            status="commented",
            activity="idle",
            is_terminated=False,
            last_activity_at=_ts("2026-11-24T01:17:31Z"),
            updated_at=_ts("2026-11-24T01:17:31Z"),
            pr_numbers=(),
            last_turn=cut_turn,
            progress=self._progress(_ts("2026-11-24T00:47:40Z")),
        )
        hechos = self._detect(worker, orch, _ts("2026-11-24T01:05:00Z"))
        self.assertEqual([h.kind for h in hechos], ["F7_turn_cut"])
        hecho = hechos[0]
        self.assertEqual(
            hecho.fact_key,
            "f7:goncloud-orbit:goncloud-orbit-35:e37336fe-66cb-46b7-b29a-c080e614b326",
        )
        self.assertIn("por falta de respuesta", hecho.summary)
        self.assertIn("2026-11-24T01:03:06Z", hecho.summary)
        self.assertIn("sin cambiar de modelo", hecho.summary)
        self.assertEqual(hecho.target, "orchestrator")
        self.assertNotIn("F1_worker_idle", [h.kind for h in hechos])

    def test_a_cut_worker_that_f1_would_wake_gets_only_the_cut(self) -> None:
        from timbre.models import TurnSnapshot

        # The worker went idle at the cut, after the coordinator's last move: F1 alone
        # would sound. F6/F7 run first and mark it, so the coordinator hears it once.
        orch = _session("goncloud-orbit-32", "goncloud-orbit", role="orchestrator",
                        status="working", last_activity_at=_ts("2026-11-24T00:30:00Z"))
        cut_turn = TurnSnapshot(id="turn-cut", state="failed", started_at=_ts("2026-11-24T00:02:08Z"),
                                completed_at=_ts("2026-11-24T01:03:06Z"), error=self.CUT_ERROR)
        worker = replace(
            _session("goncloud-orbit-35", "goncloud-orbit", status="working",
                     last_activity_at=_ts("2026-11-24T01:03:06Z")),
            last_turn=cut_turn,
        )
        hechos = self._detect(worker, orch, _ts("2026-11-24T01:10:00Z"))
        self.assertEqual([h.kind for h in hechos], ["F7_turn_cut"])

    def test_a_cut_turn_sounds_when_its_successor_already_finished(self) -> None:
        from timbre.models import TurnSnapshot

        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T01:17:00Z"),
        )
        cut = TurnSnapshot(
            id="cut-turn",
            state="failed",
            started_at=_ts("2026-11-24T00:02:08Z"),
            completed_at=_ts("2026-11-24T01:03:06Z"),
            error=self.CUT_ERROR,
        )
        successor = TurnSnapshot(
            id="successor",
            state="completed",
            started_at=_ts("2026-11-24T01:03:06Z"),
            completed_at=_ts("2026-11-24T01:17:31Z"),
            error=None,
        )
        worker = replace(
            _session(
                "goncloud-orbit-35",
                "goncloud-orbit",
                status="commented",
                activity="idle",
                last_activity_at=_ts("2026-11-24T01:17:31Z"),
            ),
            last_turn=successor,
            failed_turns=(cut,),
            progress=self._progress(_ts("2026-11-24T01:16:58Z")),
        )
        hechos = self._detect(worker, orch, _ts("2026-11-24T01:18:01Z"))
        self.assertEqual([h.kind for h in hechos], ["F7_turn_cut"])
        self.assertEqual(
            hechos[0].fact_key, "f7:goncloud-orbit:goncloud-orbit-35:cut-turn"
        )

    def test_a_successor_that_also_stalls_gets_its_own_f6_after_the_cut(self) -> None:
        from timbre.models import TurnSnapshot

        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T01:02:00Z"),
        )
        cut = TurnSnapshot(
            id="cut-turn",
            state="failed",
            started_at=_ts("2026-11-24T00:02:08Z"),
            completed_at=_ts("2026-11-24T01:03:06Z"),
            error=self.CUT_ERROR,
        )
        worker = replace(
            _session(
                "goncloud-orbit-35",
                "goncloud-orbit",
                status="working",
                activity="active",
                last_activity_at=_ts("2026-11-24T01:13:00Z"),
            ),
            last_turn=cut,
            open_turn=self._open_turn(_ts("2026-11-24T01:03:06Z")),
            progress=self._progress(_ts("2026-11-24T00:47:40Z")),
        )
        # 62 s before the successor's own ten minutes: only the cut is news.
        early = self._detect(worker, orch, _ts("2026-11-24T01:04:00Z"))
        self.assertEqual([h.kind for h in early], ["F7_turn_cut"])
        # Once the successor itself has been silent ten minutes, it needs its own notice.
        late = self._detect(worker, orch, _ts("2026-11-24T01:13:30Z"))
        self.assertEqual(
            sorted(h.kind for h in late), ["F6_worker_hung", "F7_turn_cut"]
        )
        f6 = next(h for h in late if h.kind == "F6_worker_hung")
        self.assertEqual(
            f6.fact_key, "f6:goncloud-orbit:goncloud-orbit-35:2026-11-24T01:03:06Z"
        )

    def test_unreadable_transcript_is_not_reported_as_no_output(self) -> None:
        orch, worker = self._pair()
        worker = replace(worker, progress=None, progress_readable=False)
        self.assertEqual(self._detect(worker, orch, self.CAPTURED_AT), ())

    def test_a_successor_without_output_does_not_borrow_the_previous_step(self) -> None:
        orch, worker = self._pair()
        worker = replace(
            worker,
            # Output belongs to turn 1; the open turn started later and is silent.
            progress=self._progress(_ts("2026-11-24T00:47:40Z")),
            open_turn=self._open_turn(_ts("2026-11-24T00:50:00Z")),
        )
        hechos = self._detect(worker, orch, _ts("2026-11-24T01:00:00Z"))
        self.assertEqual([h.kind for h in hechos], ["F6_worker_hung"])
        self.assertIn("ninguna salida desde que empezó el turno", hechos[0].summary)
        self.assertNotIn("command:", hechos[0].summary)

    def test_a_cut_turn_stops_sounding_after_the_freshness_window(self) -> None:
        from timbre.models import TurnSnapshot

        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T01:20:00Z"),
        )
        worker = SessionSnapshot(
            id="goncloud-orbit-35",
            project_id="goncloud-orbit",
            role="worker",
            status="working",
            activity="active",
            is_terminated=False,
            last_activity_at=_ts("2026-11-24T01:11:31Z"),
            updated_at=_ts("2026-11-24T01:11:31Z"),
            pr_numbers=(),
            last_turn=TurnSnapshot(
                id="cut-turn",
                state="failed",
                started_at=_ts("2026-11-24T00:02:08Z"),
                completed_at=_ts("2026-11-24T01:03:06Z"),
                error=self.CUT_ERROR,
            ),
            open_turn=self._open_turn(_ts("2026-11-24T01:03:06Z")),
            progress=self._progress(_ts("2026-11-24T01:11:31Z")),
        )
        # A running successor does not hide the cut, but an old one is not replayed.
        fresh = self._detect(worker, orch, _ts("2026-11-24T01:12:00Z"))
        self.assertEqual([h.kind for h in fresh], ["F7_turn_cut"])
        stale = self._detect(worker, orch, _ts("2026-11-24T01:20:00Z"))
        self.assertEqual(stale, ())

    def test_cut_turn_still_tells_the_coordinator_when_a_new_turn_started(self) -> None:
        from timbre.models import TurnSnapshot

        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T01:02:00Z"),
        )
        worker = SessionSnapshot(
            id="goncloud-orbit-35",
            project_id="goncloud-orbit",
            role="worker",
            status="working",
            activity="active",
            is_terminated=False,
            last_activity_at=_ts("2026-11-24T01:03:06Z"),
            updated_at=_ts("2026-11-24T01:03:06Z"),
            pr_numbers=(),
            last_turn=TurnSnapshot(
                id="cut-turn",
                state="failed",
                started_at=_ts("2026-11-24T00:02:08Z"),
                completed_at=_ts("2026-11-24T01:03:06Z"),
                error=self.CUT_ERROR,
            ),
            open_turn=self._open_turn(_ts("2026-11-24T01:03:06Z")),
            progress=self._progress(_ts("2026-11-24T00:47:40Z")),
        )
        hechos = self._detect(worker, orch, _ts("2026-11-24T01:04:00Z"))
        self.assertEqual([h.kind for h in hechos], ["F7_turn_cut"])

    def test_old_cut_turn_is_not_replayed(self) -> None:
        from timbre.models import TurnSnapshot

        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T04:00:00Z"),
        )
        worker = SessionSnapshot(
            id="goncloud-orbit-35",
            project_id="goncloud-orbit",
            role="worker",
            status="commented",
            activity="idle",
            is_terminated=False,
            last_activity_at=_ts("2026-11-24T01:17:31Z"),
            updated_at=_ts("2026-11-24T01:17:31Z"),
            pr_numbers=(),
            last_turn=TurnSnapshot(
                id="cut-old",
                state="failed",
                started_at=_ts("2026-11-24T00:02:08Z"),
                completed_at=_ts("2026-11-24T01:03:06Z"),
                error=self.CUT_ERROR,
            ),
        )
        self.assertEqual(self._detect(worker, orch, _ts("2026-11-24T04:30:00Z")), ())

    def test_quota_failure_is_not_a_cut_turn(self) -> None:
        from timbre.models import TurnSnapshot

        orch = _session(
            "goncloud-orbit-32",
            "goncloud-orbit",
            role="orchestrator",
            status="working",
            activity="idle",
            last_activity_at=_ts("2026-11-24T00:46:00Z"),
        )
        worker = SessionSnapshot(
            id="goncloud-orbit-35",
            project_id="goncloud-orbit",
            role="worker",
            status="commented",
            activity="idle",
            is_terminated=False,
            last_activity_at=_ts("2026-11-24T00:47:40Z"),
            updated_at=_ts("2026-11-24T00:47:40Z"),
            pr_numbers=(),
            last_turn=TurnSnapshot(
                id="quota-turn",
                state="failed",
                started_at=_ts("2026-11-24T00:02:08Z"),
                completed_at=_ts("2026-11-24T00:50:00Z"),
                error="provider.quota: usage limit reached for this 5 hour window",
            ),
        )
        hechos = self._detect(worker, orch, _ts("2026-11-24T00:52:00Z"))
        self.assertNotIn("F7_turn_cut", [h.kind for h in hechos])


class TestTheReportTheCoordinatorNeverSaw(unittest.TestCase):
    """A pending report is news for the coordinator even without a new turn.

    Real values from 2026-11-24: `goncloud-orbit-40`'s only turn ended at
    17:14:45.362816Z, `goncloud-orbit-39` finished its turn at 17:17:18Z, and the
    reports at 17:17:28, 17:42:32 and 17:44:15 stayed pending in `ao.db`.
    """

    PROJECT = "goncloud-orbit"
    ORCH = "goncloud-orbit-39"
    WORKER = "goncloud-orbit-40"

    def _orch(self, last_at: str = "2026-11-24T17:17:18Z", activity: str = "idle") -> SessionSnapshot:
        return _session(
            self.ORCH,
            self.PROJECT,
            role="orchestrator",
            status="idle",
            activity=activity,
            last_activity_at=_ts(last_at),
        )

    def _worker(
        self,
        last_at: str = "2026-11-24T17:14:45.362816Z",
        *,
        activity: str = "idle",
        is_terminated: bool = False,
    ) -> SessionSnapshot:
        return _session(
            self.WORKER,
            self.PROJECT,
            role="worker",
            activity=activity,
            is_terminated=is_terminated,
            last_activity_at=_ts(last_at),
        )

    def _report(self, report_id: str, created_at: str, *, session: str | None = None) -> PendingReport:
        return PendingReport(
            id=report_id,
            session_id=session or self.WORKER,
            project_id=self.PROJECT,
            state="needs_input",
            created_at=_ts(created_at),
        )

    def _foto(
        self,
        captured_at: str,
        *,
        orch: SessionSnapshot | None = None,
        worker: SessionSnapshot | None = None,
        reports: tuple[PendingReport, ...] = (),
    ) -> Foto:
        return _make_foto(
            _ts(captured_at),
            projects=(ProjectInfo(id=self.PROJECT, github_repo=None),),
            sessions=(orch or self._orch(), worker or self._worker()),
            pending_reports=reports,
        )

    def test_a_pending_report_newer_than_the_coordinator_wakes_it_once(self) -> None:
        reports = (
            self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z"),
        )
        hechos = detect(None, self._foto("2026-11-24T17:45:01Z", reports=reports))
        self.assertEqual([h.kind for h in hechos], ["F8_worker_report"])
        hecho = hechos[0]
        self.assertEqual(hecho.target, "orchestrator")
        self.assertEqual(hecho.orchestrator_id, self.ORCH)
        self.assertEqual(hecho.session_id, self.WORKER)
        self.assertEqual(
            hecho.fact_key, f"f8:{self.PROJECT}:{self.WORKER}:rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64"
        )
        self.assertIn("dejó un reporte sin entregar", hecho.summary)
        self.assertIn("2026-11-24T17:42:32Z", hecho.summary)
        self.assertIn(f"ao session get {self.WORKER} --transcript 20", hecho.summary)
        self.assertEqual(hecho.event_at, _ts("2026-11-24T17:42:32.575454Z"))

    def test_a_report_the_coordinator_already_answered_is_not_news(self) -> None:
        # The coordinator's turn finished at 18:28:23Z, after every report.
        reports = (
            self._report("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b", "2026-11-24T17:44:15.6168078Z"),
        )
        hechos = detect(
            None,
            self._foto(
                "2026-11-24T18:29:01Z",
                orch=self._orch("2026-11-24T18:28:23Z"),
                worker=self._worker("2026-11-24T18:26:24.8092607Z"),
                reports=reports,
            ),
        )
        self.assertEqual(hechos, ())

    def test_the_same_report_keeps_the_same_key_while_it_waits(self) -> None:
        reports = (
            self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z"),
        )
        first = detect(None, self._foto("2026-11-24T17:45:01Z", reports=reports))
        later = detect(None, self._foto("2026-11-24T17:52:01Z", reports=reports))
        self.assertEqual([h.fact_key for h in first], [h.fact_key for h in later])

    def test_two_reports_in_one_tick_are_one_fact_keyed_by_the_newest(self) -> None:
        reports = (
            self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z"),
            self._report("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b", "2026-11-24T17:44:15.6168078Z"),
        )
        hechos = detect(None, self._foto("2026-11-24T17:45:01Z", reports=reports))
        self.assertEqual([h.kind for h in hechos], ["F8_worker_report"])
        self.assertTrue(hechos[0].fact_key.endswith("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b"))
        self.assertIn("2 reportes sin entregar", hechos[0].summary)
        self.assertIn("el último 2026-11-24T17:44:15Z", hechos[0].summary)

    def test_a_new_report_after_a_delivered_one_sounds_again(self) -> None:
        old = self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z")
        new = self._report("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b", "2026-11-24T17:44:15.6168078Z")
        self.assertNotEqual(
            detect(None, self._foto("2026-11-24T17:43:20Z", reports=(old,)))[0].fact_key,
            detect(None, self._foto("2026-11-24T17:45:01Z", reports=(old, new)))[0].fact_key,
        )

    def test_a_terminated_worker_report_is_news(self) -> None:
        # The worker can report done and be terminated before the next tick.
        reports = (
            self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z"),
        )
        hechos = detect(
            None,
            self._foto(
                "2026-11-24T17:45:01Z",
                worker=self._worker(is_terminated=True),
                reports=reports,
            ),
        )
        self.assertEqual([h.kind for h in hechos], ["F8_worker_report"])

    def test_a_report_written_during_the_coordinators_turn_is_not_seen(self) -> None:
        # The turn began at 17:17:10 and ended at 17:17:18; the report landed in
        # between, so no turn could have carried it.
        orch = SessionSnapshot(
            id=self.ORCH,
            project_id=self.PROJECT,
            role="orchestrator",
            status="idle",
            activity="idle",
            is_terminated=False,
            last_activity_at=_ts("2026-11-24T17:17:18Z"),
            updated_at=_ts("2026-11-24T17:17:18Z"),
            pr_numbers=(),
            last_turn=TurnSnapshot(
                id="ec58bf14",
                state="completed",
                started_at=_ts("2026-11-24T17:17:10Z"),
                completed_at=_ts("2026-11-24T17:17:18Z"),
                error=None,
            ),
        )
        report = self._report("rpt_d8945793-0495-4cee-80da-fbf796a932f5", "2026-11-24T17:17:15Z")
        hechos = detect(None, self._foto("2026-11-24T17:19:01Z", orch=orch, reports=(report,)))
        self.assertEqual([h.kind for h in hechos], ["F8_worker_report"])

    def test_a_report_before_the_coordinators_last_turn_is_seen(self) -> None:
        orch = SessionSnapshot(
            id=self.ORCH,
            project_id=self.PROJECT,
            role="orchestrator",
            status="idle",
            activity="idle",
            is_terminated=False,
            last_activity_at=_ts("2026-11-24T18:28:23Z"),
            updated_at=_ts("2026-11-24T18:28:23Z"),
            pr_numbers=(),
            last_turn=TurnSnapshot(
                id="c01aacff",
                state="completed",
                started_at=_ts("2026-11-24T18:26:08Z"),
                completed_at=_ts("2026-11-24T18:28:23Z"),
                error=None,
            ),
        )
        report = self._report("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b", "2026-11-24T17:44:15.6168078Z")
        hechos = detect(None, self._foto("2026-11-24T18:29:01Z", orch=orch, reports=(report,)))
        self.assertEqual(hechos, ())

    def test_a_checkpoint_is_not_something_to_read(self) -> None:
        checkpoint = PendingReport(
            id="rpt_2201939a-bbe5-433f-b72c-b0213d4d1b72",
            session_id=self.WORKER,
            project_id=self.PROJECT,
            state="checkpoint",
            created_at=_ts("2026-11-24T17:42:32.575454Z"),
        )
        self.assertEqual(
            detect(None, self._foto("2026-11-24T17:45:01Z", reports=(checkpoint,))), ()
        )

    def test_the_notice_fits_the_message_cap_with_production_ids(self) -> None:
        reports = (
            self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z"),
            self._report("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b", "2026-11-24T17:44:15.6168078Z"),
        )
        hecho = detect(None, self._foto("2026-11-24T17:45:01Z", reports=reports))[0]
        notice = f"[TIMBRE] {hecho.kind} ({hecho.project_id}): {hecho.summary}"
        self.assertLessEqual(len(notice), 400)

class TestTheWorkerNobodyAnnounced(unittest.TestCase):
    t0 = _ts("2026-11-26T20:00:00Z")

    def _foto(self, seconds: int, *sessions: SessionSnapshot) -> Foto:
        return _make_foto(
            self.t0 + timedelta(seconds=seconds),
            projects=(ProjectInfo(id="orbit", github_repo=None),),
            sessions=sessions,
        )

    def _orch(self, session_id: str = "orbit-1") -> SessionSnapshot:
        return _session(session_id, "orbit", role="orchestrator", last_activity_at=self.t0)

    def _worker(self, session_id: str, *, is_terminated: bool = False) -> SessionSnapshot:
        return _session(
            session_id,
            "orbit",
            activity="active",
            is_terminated=is_terminated,
            last_activity_at=self.t0 + timedelta(seconds=30),
        )

    def test_a_worker_that_appears_wakes_its_coordinator_once(self) -> None:
        prev = self._foto(0, self._orch(), self._worker("orbit-2"))
        curr = self._foto(60, self._orch(), self._worker("orbit-2"), self._worker("orbit-3"))

        hechos = detect(prev, curr)

        self.assertEqual([h.kind for h in hechos], ["F9_worker_new"])
        self.assertEqual(hechos[0].session_id, "orbit-3")
        self.assertEqual(hechos[0].orchestrator_id, "orbit-1")
        self.assertEqual(hechos[0].target, "orchestrator")
        self.assertIn("ao session get orbit-3 --transcript 40", hechos[0].summary)
        self.assertIn("Compuerta de plan", hechos[0].summary)

        later = self._foto(120, self._orch(), self._worker("orbit-2"), self._worker("orbit-3"))
        self.assertEqual(detect(curr, later), ())

    def test_without_a_previous_foto_no_worker_counts_as_new(self) -> None:
        curr = self._foto(60, self._orch(), self._worker("orbit-2"), self._worker("orbit-3"))
        self.assertEqual(detect(None, curr), ())

    def test_a_new_coordinator_or_a_dead_worker_is_not_announced(self) -> None:
        prev = self._foto(0, self._orch())
        curr = self._foto(
            60,
            self._orch(),
            self._orch("orbit-9"),
            self._worker("orbit-4", is_terminated=True),
        )
        self.assertEqual(detect(prev, curr), ())

    def test_the_notice_keeps_its_action_whole_under_the_cap(self) -> None:
        long_id = "goncloud-orbit-temporada-invierno-" + "x" * 30
        prev = self._foto(0, self._orch())
        curr = self._foto(60, self._orch(), self._worker(long_id))
        (hecho,) = detect(prev, curr)
        message = f"[TIMBRE] {hecho.kind} (orbit): {hecho.summary}"
        self.assertLessEqual(len(message), 400)
        self.assertTrue(message.endswith("antes de que siga programando."))



class TestTheCiFactsCarryTheirPr(unittest.TestCase):
    """F2a, F2b, F3a and F3b name their PR in a field, not only inside the key."""

    def test_ci_facts_carry_their_pr_number(self) -> None:
        t0 = _ts("2026-11-22T12:00:00Z")
        t1 = t0 + timedelta(hours=1)
        projects = (ProjectInfo(id="proj-ci", github_repo="gon0801/repo"),)
        sessions = (
            _session("proj-ci-1", "proj-ci", role="orchestrator", last_activity_at=t1),
            _session("proj-ci-2", "proj-ci", last_activity_at=t0, pr_numbers=(10,)),
        )

        def review(pr: int, run: str, status: str, verdict: str) -> ReviewSnapshot:
            return ReviewSnapshot("proj-ci-2", "proj-ci", pr, f"sha-{pr}", run, status, verdict, t0)  # type: ignore[arg-type]

        def foto(at: datetime, ci_10: str, *new: SessionSnapshot) -> Foto:
            return _make_foto(
                at,
                projects=projects,
                sessions=(*sessions, *new),
                reviews=(
                    review(20, "run-20", "complete", "approved"),
                    review(30, "run-30", "cancelled", ""),
                    review(40, "run-40", "running", ""),
                ),
                open_prs=tuple(
                    PrSnapshot("proj-ci", n, "OPEN", f"sha-{n}", ci, at)  # type: ignore[arg-type]
                    for n, ci in ((10, ci_10), (20, "passing"), (30, "none"), (40, "none"))
                ),
            )

        newcomer = _session("proj-ci-3", "proj-ci", activity="active", last_activity_at=t1)
        hechos = detect(foto(t0, "pending"), foto(t1, "passing", newcomer))

        self.assertEqual(
            [(h.kind, h.fact_key, h.pr_number) for h in hechos if h.kind.startswith(("F2", "F3"))],
            [
                ("F2_ci_done", "f2b:proj-ci:pr10:sha-10:passing", 10),
                ("F2_pr_approved", "f2a:proj-ci:pr20:sha-20", 20),
                ("F3_review_cancelled", "f3a:proj-ci:pr30:run-30", 30),
                ("F3_review_stalled", "f3b:proj-ci:pr40:run-40", 40),
            ],
        )
        self.assertEqual(
            [(h.kind, h.pr_number) for h in hechos if not h.kind.startswith(("F2", "F3"))],
            [("F9_worker_new", None)],
        )
        for hecho in hechos:
            self.assertEqual(Hecho.from_dict(hecho.to_dict()), hecho)
        old = {key: value for key, value in hechos[0].to_dict().items() if key != "pr_number"}
        self.assertIsNone(Hecho.from_dict(old).pr_number)


def _sha(pr: int) -> str:
    return f"{pr}cafe".ljust(40, "f")


class TestTheCoordinatorReadsSpanish(unittest.TestCase):
    """F2a, F2b, F3a and F3b reach the coordinator in plain Spanish (PR-ES, plan §11.6)."""

    t0 = _ts("2026-11-29T12:00:00Z")
    t1 = t0 + timedelta(hours=1)

    def _foto(
        self,
        at: datetime,
        ci: str,
        *,
        pid: str = "proj-es",
        worker: str = "proj-es-2",
        run: str = "run-{}",
        pr0: int = 0,
    ) -> Foto:
        def review(pr: int, status: str, verdict: str = "") -> ReviewSnapshot:
            return ReviewSnapshot(
                worker, pid, pr0 + pr, _sha(pr0 + pr), run.format(pr0 + pr), status, verdict, self.t0  # type: ignore[arg-type]
            )

        prs = ((10, ci), (11, "failing" if ci == "passing" else ci), (20, "passing"), (21, "none"),
               (30, "none"), (31, "none"), (40, "none"), (41, "none"))
        return _make_foto(
            at,
            projects=(ProjectInfo(id=pid, github_repo="gon0801/repo"),),
            sessions=(
                _session(f"{pid}-1", pid, role="orchestrator", last_activity_at=self.t1),
                # Another worker listed first: F3 must name the reviewed worker, not the first one.
                _session(f"{pid}-0", pid, last_activity_at=self.t0),
                _session(worker, pid, last_activity_at=self.t0, pr_numbers=(pr0 + 10, pr0 + 11)),
            ),
            reviews=(
                review(20, "complete", "approved"),
                review(21, "complete", "approved"),
                review(30, "cancelled"),
                review(31, "failed"),
                review(40, "running"),
                review(41, "pending"),
            ),
            open_prs=tuple(
                PrSnapshot(pid, pr0 + pr, "OPEN", _sha(pr0 + pr), state, at)  # type: ignore[arg-type]
                for pr, state in prs
            ),
        )

    def test_coordinator_summaries_are_spanish(self) -> None:
        hechos = detect(self._foto(self.t0, "pending"), self._foto(self.t1, "passing"))
        rerun = "Lanza otra con ao review trigger proj-es-2 --rerun o con otro revisor."

        self.assertEqual(
            [(h.kind, h.fact_key, h.summary) for h in hechos],
            [
                ("F2_ci_done", f"f2b:proj-es:pr10:{_sha(10)}:passing",
                 "PR #10 en 10cafeff: CI terminó con éxito"),
                ("F2_ci_done", f"f2b:proj-es:pr11:{_sha(11)}:failing",
                 "PR #11 en 11cafeff: CI terminó con fallo"),
                ("F2_pr_approved", f"f2a:proj-es:pr20:{_sha(20)}",
                 "PR #20 aprobado sobre 20cafeff con CI en verde. Intégralo con "
                 f"gh pr merge 20 --merge --match-head-commit {_sha(20)}."),
                ("F2_pr_approved", f"f2a:proj-es:pr21:{_sha(21)}",
                 "PR #21 aprobado sobre 21cafeff y no tiene CI. Pega en el PR la salida real de las "
                 f"pruebas e intégralo con gh pr merge 21 --merge --match-head-commit {_sha(21)}."),
                ("F3_review_cancelled", "f3a:proj-es:pr30:run-30",
                 f"La revisión run-30 del PR #30 se canceló. {rerun}"),
                ("F3_review_cancelled", "f3a:proj-es:pr31:run-31",
                 f"La revisión run-31 del PR #31 falló. {rerun}"),
                ("F3_review_stalled", "f3b:proj-es:pr40:run-40",
                 f"La revisión run-40 del PR #40 lleva 3600s en curso sin veredicto. {rerun}"),
                ("F3_review_stalled", "f3b:proj-es:pr41:run-41",
                 f"La revisión run-41 del PR #41 lleva 3600s pendiente sin veredicto. {rerun}"),
            ],
        )
        for hecho in hechos:
            with self.subTest(fact_key=hecho.fact_key):
                self.assertLessEqual(len(f"[TIMBRE] {hecho.kind} ({hecho.project_id}): {hecho.summary}"), 400)

    def test_the_longest_spanish_notices_fit_whole_under_the_cap(self) -> None:
        """Production-sized ids, 5-digit PRs and a week-long stall: every action survives."""
        long = {
            "pid": "goncloud-orbit-temporada-invierno-2026",
            "worker": "goncloud-orbit-temporada-invierno-2026-" + "x" * 25,
            "run": "run_94574b08-8552-4ca4-85ce-b8bd2c60de64-{}",
            "pr0": 99900,
        }
        late = self.t0 + timedelta(days=7)
        hechos = detect(self._foto(self.t0, "pending", **long), self._foto(late, "passing", **long))
        self.assertEqual(len(hechos), 8)
        for hecho in hechos:
            with self.subTest(fact_key=hecho.fact_key):
                notice = f"[TIMBRE] {hecho.kind} ({hecho.project_id}): {hecho.summary}"
                self.assertLessEqual(len(notice), 400)
                self.assertTrue(
                    notice.endswith(("--rerun o con otro revisor.", "fffff.", "un PR sin CI.", "con éxito",
                                     "con fallo")),
                    notice,
                )

    def test_an_f1_with_its_f2b_splits_where_the_english_notice_did(self) -> None:
        """The text never moves a key or a client_message_id.

        F2a, F3a and F3b always go alone, so their client_message_id is the hash of
        their key. An F2b shares its worker's notice with F1 while both fit the cap,
        and the notice's id hashes the keys it carries, so its Spanish text keeps the
        English length: on both sides of the cap the notices and ids stay the same.
        """
        for kind in ("F2_pr_approved", "F3_review_cancelled", "F3_review_stalled"):
            self.assertEqual(KINDS[kind].groups_with, frozenset())

        def english(hecho: Hecho) -> Hecho:
            if hecho.kind != "F2_ci_done":
                return hecho
            _, _, pr, sha, state = hecho.fact_key.split(":")
            return replace(hecho, summary=f"PR #{pr[2:]} CI pending -> {state} on {sha[:8]}")

        def plan(hechos: tuple[Hecho, ...]) -> list[tuple[str, str]]:
            return [(n.fact_key, fact_client_message_id(n.fact_key)) for n, _ in _plan_notices(hechos, {})]

        shapes: set[int] = set()
        for length in range(8, 31):
            pid = "p" * length
            for state in ("passing", "failing"):
                with self.subTest(pid_length=length, state=state):
                    def foto(at: datetime, ci: str) -> Foto:
                        return _make_foto(
                            at,
                            projects=(ProjectInfo(id=pid, github_repo="gon0801/repo"),),
                            sessions=(
                                _session(f"{pid}-1", pid, role="orchestrator", last_activity_at=self.t0),
                                _session(f"{pid}-2", pid, last_activity_at=self.t0 + timedelta(seconds=1),
                                         pr_numbers=(10,)),
                            ),
                            open_prs=(PrSnapshot(pid, 10, "OPEN", _sha(10), ci, at),),  # type: ignore[arg-type]
                        )

                    hechos = detect(foto(self.t0, "pending"), foto(self.t0 + timedelta(seconds=1001), state))
                    self.assertEqual([h.kind for h in hechos], ["F1_worker_idle", "F2_ci_done"])
                    spanish = plan(hechos)
                    self.assertEqual(spanish, plan(tuple(english(h) for h in hechos)))
                    shapes.add(len(spanish))
        # Short ids share one notice, long ones split in two: the cap was crossed.
        self.assertEqual(shapes, {1, 2})


if __name__ == "__main__":
    unittest.main()
