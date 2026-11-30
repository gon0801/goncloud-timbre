"""Boundaries and negatives: F2, F3, F4 and F5 at their measured edges."""

from __future__ import annotations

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
    parse_utc_timestamp,
)
from timbre.cli import EXIT_CLI_CONTRACT_ERROR, EXIT_DAEMON_OFFLINE, EXIT_OK, main
from timbre.ledger import Baseline
from timbre.decide import fact_client_message_id, plan_notices as _plan_notices
from timbre.lector import CmdResult
from timbre.models import KINDS

import sys

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.detector_fixtures import *  # noqa: E402,F401,F403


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
        self.assertEqual(detect(foto).hechos, ())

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
        self.assertEqual(detect(foto).hechos, ())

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
        self.assertEqual(detect(foto).hechos, ())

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
        self.assertEqual(detect(curr).hechos, ())

        # With prev_foto -> pending->passing and pending->failing emit, passing->passing does not
        hechos = detect(curr, baseline=Baseline.from_foto(prev_pending)).hechos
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

        active = detect(at(60, "active"), baseline=Baseline.from_foto(prev))
        self.assertEqual(active.hechos, ())
        self.assertEqual(active.held_ci, frozenset({("proj-hold", 40)}))

        moving = detect(at(119, "idle"), baseline=Baseline.from_foto(prev))
        self.assertEqual(moving.hechos, ())
        self.assertEqual(moving.held_ci, frozenset({("proj-hold", 40)}))

        settled = detect(at(120, "idle"), baseline=Baseline.from_foto(prev))
        self.assertEqual([h.kind for h in settled.hechos], ["F2_ci_done"])
        self.assertEqual(
            settled.hechos[0].fact_key, "f2b:proj-hold:pr40:sha40:passing"
        )
        self.assertEqual(settled.hechos[0].session_id, "proj-hold-2")
        self.assertEqual(settled.held_ci, frozenset())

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

        self.assertEqual([h.kind for h in detect(foto).hechos], ["F2_pr_approved"])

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

        detection = detect(curr, baseline=Baseline.from_foto(prev))
        self.assertEqual(detection.hechos, ())
        self.assertEqual(detection.held_ci, frozenset({("proj-rev", 60)}))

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
        hechos = detect(_make_foto(now, projects=projects, sessions=sessions, reviews=reviews, open_prs=open_prs)).hechos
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
            return detect(_make_foto(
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
                )).hechos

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
        hechos_pr = detect(_make_foto(
                now,
                projects=projects,
                sessions=(dead_orch, dead_worker_pr),
                open_prs=(PrSnapshot("proj-f4", 40, "OPEN", "sha40", "passing", term_ts),),
            )).hechos
        self.assertEqual(len(hechos_pr), 1)
        self.assertEqual(hechos_pr[0].kind, "F4_orch_terminated")
        self.assertEqual(hechos_pr[0].target, "david")
        self.assertEqual(hechos_pr[0].orchestrator_id, "proj-f4-1")
        self.assertEqual(
            hechos_pr[0].fact_key,
            "f4:proj-f4:proj-f4-1:2026-11-22T13:50:00Z",
        )

        # Case 2: terminated orchestrator + live non-merged worker -> F4_orch_terminated
        hechos_worker = detect(_make_foto(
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
            )).hechos
        self.assertEqual([h.kind for h in hechos_worker], ["F4_orch_terminated"])

        # Case 3: all work done (no open PR, worker is merged or terminated) -> 0 hechos
        hechos_done = detect(_make_foto(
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
            )).hechos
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
        hechos_live = detect(_make_foto(
                now,
                projects=projects,
                sessions=(dead_orch, live_orch),
                open_prs=(PrSnapshot("proj-f4", 40, "OPEN", "sha40", "passing", now),),
            )).hechos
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
            detect(_make_foto(
                    pr_ts + timedelta(seconds=7199),
                    projects=projects,
                    sessions=sessions,
                    open_prs=open_prs,
                )).hechos,
            (),
        )

        # At last_move + 7200s -> F5 for David and for the orchestrator
        hechos = detect(_make_foto(
                pr_ts + timedelta(seconds=7200),
                projects=projects,
                sessions=sessions,
                open_prs=open_prs,
            )).hechos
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
        hechos_4h = detect(_make_foto(
                pr_ts + timedelta(hours=4),
                projects=projects,
                sessions=sessions,
                open_prs=open_prs,
            )).hechos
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
            detect(_make_foto(
                    orch_ts + timedelta(hours=5),
                    projects=projects,
                    sessions=sessions,
                    open_prs=(),
                )).hechos,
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
        hechos = detect(_make_foto(
                now,
                projects=projects,
                sessions=(dead_orch, dead_worker),
                open_prs=(
                    PrSnapshot("goncloud-orbit", 744, "OPEN", "sha744", "passing", now),
                ),
            )).hechos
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
        hechos = detect(_make_foto(
                now,
                projects=projects,
                sessions=(dead_orch, dead_worker),
                open_prs=(
                    PrSnapshot("goncloud-orbit", 741, "OPEN", "sha741", "passing", term_ts),
                ),
            )).hechos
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
            detect(_make_foto(
                    now,
                    projects=projects,
                    sessions=idle_only,
                    open_prs=(
                        PrSnapshot("goncloud-orbit", 744, "OPEN", "sha744", "passing", owned_pr_ts),
                    ),
                )).hechos,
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
        hechos = detect(_make_foto(
                now,
                projects=projects,
                sessions=sessions_with_owned,
                open_prs=(
                    PrSnapshot("goncloud-orbit", 741, "OPEN", "sha741", "passing", owned_pr_ts),
                    PrSnapshot("goncloud-orbit", 744, "OPEN", "sha744", "passing", foreign_pr_ts),
                ),
            )).hechos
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
        self.assertEqual(detect(foto).hechos, ())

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
        hechos = detect(foto).hechos
        self.assertEqual([h.kind for h in hechos], ["F2_pr_approved"])
        self.assertEqual(hechos[0].fact_key, f"f2a:proj-sha:pr88:{new_sha}")


if __name__ == "__main__":
    unittest.main()
