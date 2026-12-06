"""Explicit project closure (`F11_project_closed`) through `detect`."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path
import sys
import unittest

from timbre.detector import detect
from timbre.ledger import Baseline, CutMemo
from timbre.models import (
    GapScope,
    Hecho,
    PendingReport,
    ProgressSnapshot,
    ProjectInfo,
    PrSnapshot,
    ReadGap,
    SessionSnapshot,
    TurnSnapshot,
    parse_utc_timestamp,
)

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.detector_fixtures import _make_foto, _session, _sha  # noqa: E402

PROJECT = "proj-10"
ORCH = "sess-1"
WORKER = "sess-20"
REPO = "owner/repo-1"


def _ts(raw: str) -> datetime:
    return parse_utc_timestamp(raw)


CLOSED_AT = _ts("2026-12-06T10:02:21Z")
ORCH_AT = _ts("2026-12-06T10:02:46Z")
WORKER_LAST = _ts("2026-12-06T10:01:23Z")
WORKER_UPD = _ts("2026-12-06T10:01:27Z")


def _closure(
    *,
    entry_id: str = "id-4",
    kind: str = "closed",
    declared_at: datetime = CLOSED_AT,
    summary: str = "18 PRs integrados en main, auditoría final aprobada y 0 PRs abiertos.",
):
    from timbre.models import ClosureSignal

    return ClosureSignal(
        id=entry_id,
        kind=kind,  # type: ignore[arg-type]
        declared_at=declared_at,
        summary=summary,
    )


def _orch(
    *,
    closure: object = None,
    last_activity_at: datetime = ORCH_AT,
    turn_started_at: datetime = _ts("2026-12-06T10:01:47Z"),
    is_terminated: bool = False,
    activity: str = "idle",
) -> SessionSnapshot:
    base = _session(
        ORCH,
        PROJECT,
        role="orchestrator",
        status="working",
        activity=activity,
        is_terminated=is_terminated,
        last_activity_at=last_activity_at,
        updated_at=last_activity_at,
    )
    turn = TurnSnapshot(
        id="turn-1",
        state="completed",
        started_at=turn_started_at,
        completed_at=last_activity_at,
        error=None,
    )
    if closure is not None:
        return replace(base, last_turn=turn, closure=closure)  # type: ignore[call-arg]
    return replace(base, last_turn=turn)


def _worker(
    session_id: str = WORKER,
    *,
    last_activity_at: datetime = WORKER_LAST,
    updated_at: datetime = WORKER_UPD,
    activity: str = "idle",
    is_terminated: bool = False,
    pr_numbers: tuple[int, ...] = (),
    **overrides: object,
) -> SessionSnapshot:
    base = _session(
        session_id,
        PROJECT,
        role="worker",
        status="working",
        activity=activity,
        is_terminated=is_terminated,
        last_activity_at=last_activity_at,
        updated_at=updated_at,
        pr_numbers=pr_numbers,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def _run_detect(
    *,
    captured_at: datetime = _ts("2026-12-06T12:04:00Z"),
    orch: SessionSnapshot | None = None,
    workers: tuple[SessionSnapshot, ...] | None = None,
    github_repo: str | None = REPO,
    open_prs: tuple[PrSnapshot, ...] = (),
    pending_reports: tuple[PendingReport, ...] = (),
    reports_error: str | None = None,
    failed_gh_repos: tuple[str, ...] = (),
    gaps: tuple[ReadGap, ...] = (),
    baseline: Baseline | None = None,
    f1_anchors: dict[str, datetime] | None = None,
) -> tuple[Hecho, ...]:
    sessions = (orch or _orch(closure=_closure()),) + (
        workers if workers is not None else (_worker(),)
    )
    foto = _make_foto(
        captured_at,
        projects=(ProjectInfo(id=PROJECT, github_repo=github_repo),),
        sessions=sessions,
        open_prs=open_prs,
        pending_reports=pending_reports,
    )
    foto = replace(
        foto,
        reports_error=reports_error,
        failed_gh_repos=failed_gh_repos,
        gaps=gaps,
    )
    return detect(foto, baseline=baseline, f1_anchors=f1_anchors).hechos


class TestProjectClosure(unittest.TestCase):
    def test_declared_closure_suppresses_f5_and_emits_f11_with_summary(self) -> None:
        hechos = _run_detect(captured_at=_ts("2026-12-06T12:04:00Z"))
        self.assertEqual([h.kind for h in hechos], ["F11_project_closed"])
        hecho = hechos[0]
        self.assertEqual(hecho.project_id, PROJECT)
        self.assertEqual(hecho.target, "david")
        self.assertEqual(hecho.orchestrator_id, ORCH)
        self.assertEqual(hecho.fact_key, f"f11:{PROJECT}:{ORCH}:id-4")
        self.assertEqual(hecho.event_at, CLOSED_AT)
        self.assertEqual(
            hecho.summary,
            "18 PRs integrados en main, auditoría final aprobada y 0 PRs abiertos.",
        )

    def test_empty_summary_uses_spanish_fallback_and_long_summary_trims_cleanly(self) -> None:
        empty_hechos = _run_detect(orch=_orch(closure=_closure(summary="   \n\t ")))
        self.assertEqual([h.kind for h in empty_hechos], ["F11_project_closed"])
        self.assertEqual(empty_hechos[0].summary, "Sin resumen.")

        long_summary = "Bloque cerrado " + ("x" * 600)
        long_hechos = _run_detect(orch=_orch(closure=_closure(summary=long_summary)))
        self.assertEqual([h.kind for h in long_hechos], ["F11_project_closed"])
        self.assertEqual(len(long_hechos[0].summary), 500)
        self.assertTrue(long_hechos[0].summary.endswith("..."))

    def test_without_closure_signal_f5_still_fires_as_today(self) -> None:
        hechos = _run_detect(orch=_orch(closure=None), captured_at=_ts("2026-12-06T12:04:00Z"))
        self.assertEqual(
            sorted((h.kind, h.target) for h in hechos),
            [("F5_stalled_2h", "david"), ("F5_stalled_2h", "orchestrator")],
        )

    def test_new_worker_pr_activity_or_reopen_marker_reopens_the_project(self) -> None:
        known = Baseline(sessions=frozenset({(PROJECT, ORCH), (PROJECT, WORKER)}))

        # 1. New worker absent from baseline -> reopens and emits F9.
        new_worker = _worker("sess-21", last_activity_at=WORKER_LAST, updated_at=WORKER_UPD)
        hechos_new = _run_detect(
            workers=(_worker(), new_worker),
            baseline=known,
            captured_at=_ts("2026-12-06T10:05:00Z"),
        )
        self.assertNotIn("F11_project_closed", [h.kind for h in hechos_new])
        self.assertIn("F9_worker_new", [h.kind for h in hechos_new])

        # 2. Owned open PR -> reopens (F5 fires after 2h).
        pr = PrSnapshot(PROJECT, 42, "OPEN", _sha(42), "passing", _ts("2026-12-06T10:01:00Z"))
        hechos_pr = _run_detect(
            workers=(_worker(pr_numbers=(42,)),),
            open_prs=(pr,),
            baseline=known,
            captured_at=_ts("2026-12-06T12:04:00Z"),
        )
        self.assertNotIn("F11_project_closed", [h.kind for h in hechos_pr])
        self.assertIn("F5_stalled_2h", [h.kind for h in hechos_pr])

        # 3. Residual worker moves after closure (last_activity_at, updated_at, progress, last_turn, active, open_turn).
        after = _ts("2026-12-06T10:03:00Z")
        moved_cases = [
            ("last_activity_at", _worker(last_activity_at=after, updated_at=WORKER_UPD)),
            ("updated_at", _worker(last_activity_at=WORKER_LAST, updated_at=after)),
            (
                "progress",
                _worker(progress=ProgressSnapshot(last_entry_at=after, last_step="command: test")),
            ),
            (
                "last_turn_completed",
                _worker(
                    last_turn=TurnSnapshot("t-2", "completed", WORKER_LAST, after, None),
                ),
            ),
            ("active", _worker(activity="active")),
            (
                "open_turn",
                _worker(open_turn=TurnSnapshot("t-run", "running", WORKER_LAST, None, None)),
            ),
        ]
        for label, moved in moved_cases:
            with self.subTest(case=label):
                hechos_moved = _run_detect(
                    workers=(moved,),
                    baseline=known,
                    captured_at=_ts("2026-12-06T12:04:00Z"),
                )
                self.assertNotIn("F11_project_closed", [h.kind for h in hechos_moved])

        # 4. Explicit REAPERTURA_ENCARGO: -> reopens and F5 fires after 2h.
        hechos_reopen = _run_detect(
            orch=_orch(closure=_closure(entry_id="id-5", kind="reopened", summary="Seguimos")),
            baseline=known,
            captured_at=_ts("2026-12-06T12:04:00Z"),
        )
        self.assertEqual(
            sorted((h.kind, h.target) for h in hechos_reopen),
            [("F5_stalled_2h", "david"), ("F5_stalled_2h", "orchestrator")],
        )

    def test_a_worker_report_during_or_after_closing_turn_keeps_project_open_and_fires_f8(
        self,
    ) -> None:
        # Report written at 10:01:55Z while closing turn started at 10:01:47Z (unseen by coordinator).
        during = PendingReport("rpt-2", WORKER, PROJECT, "needs_input", _ts("2026-12-06T10:01:55Z"))
        hechos_during = _run_detect(
            pending_reports=(during,),
            captured_at=_ts("2026-12-06T10:03:00Z"),
        )
        self.assertEqual([h.kind for h in hechos_during], ["F8_worker_report"])

        # Report written at 10:03:00Z after closure declared at 10:02:21Z.
        after = PendingReport("rpt-3", WORKER, PROJECT, "needs_input", _ts("2026-12-06T10:03:00Z"))
        hechos_after = _run_detect(
            pending_reports=(after,),
            captured_at=_ts("2026-12-06T10:04:00Z"),
        )
        self.assertEqual([h.kind for h in hechos_after], ["F8_worker_report"])

        # Control: report written at 10:01:10Z BEFORE closing turn started (10:01:47Z) allows closure.
        before = PendingReport("rpt-1", WORKER, PROJECT, "needs_input", _ts("2026-12-06T10:01:10Z"))
        hechos_before = _run_detect(
            pending_reports=(before,),
            captured_at=_ts("2026-12-06T10:03:00Z"),
        )
        self.assertEqual([h.kind for h in hechos_before], ["F11_project_closed"])

    def test_unreadable_reports_or_prs_keep_the_project_open(self) -> None:
        hechos_db = _run_detect(reports_error="database is locked")
        self.assertNotIn("F11_project_closed", [h.kind for h in hechos_db])
        self.assertIn("F5_stalled_2h", [h.kind for h in hechos_db])

        hechos_gh = _run_detect(failed_gh_repos=(REPO.upper(),))
        self.assertNotIn("F11_project_closed", [h.kind for h in hechos_gh])
        self.assertIn("F5_stalled_2h", [h.kind for h in hechos_gh])

        prs_gap = ReadGap(
            scope=GapScope.PRS,
            command="gh pr list",
            fault="transient",
            detail="timeout",
            project_ids=(PROJECT,),
        )
        hechos_gap = _run_detect(gaps=(prs_gap,))
        self.assertNotIn("F11_project_closed", [h.kind for h in hechos_gap])
        self.assertIn("F5_stalled_2h", [h.kind for h in hechos_gap])

    def test_unowned_pr_in_shared_repo_does_not_block_closure(self) -> None:
        other_pr = PrSnapshot(PROJECT, 99, "OPEN", _sha(99), "passing", _ts("2026-12-06T10:05:00Z"))
        hechos = _run_detect(open_prs=(other_pr,))
        self.assertEqual([h.kind for h in hechos], ["F11_project_closed"])

    def test_local_project_without_repo_can_close(self) -> None:
        hechos = _run_detect(github_repo=None, failed_gh_repos=("other/repo",))
        self.assertEqual([h.kind for h in hechos], ["F11_project_closed"])

    def test_killing_a_worker_after_closure_does_not_reopen_the_project(self) -> None:
        killed_at = _ts("2026-12-06T10:05:00Z")
        killed_worker = _worker(
            is_terminated=True,
            activity="exited",
            last_activity_at=killed_at,
            updated_at=killed_at,
        )
        hechos = _run_detect(workers=(killed_worker,), captured_at=_ts("2026-12-06T12:04:00Z"))
        self.assertEqual([h.kind for h in hechos], ["F11_project_closed"])

    def test_waiting_input_worker_keeps_project_open(self) -> None:
        hechos = _run_detect(
            workers=(_worker(activity="waiting_input"),),
            captured_at=_ts("2026-12-06T12:04:00Z"),
        )
        self.assertNotIn("F11_project_closed", [h.kind for h in hechos])
        self.assertIn("F5_stalled_2h", [h.kind for h in hechos])

    def test_future_dated_closure_waits_for_clock(self) -> None:
        hechos = _run_detect(captured_at=_ts("2026-12-06T10:02:20Z"))
        self.assertEqual(hechos, ())

    def test_pre_closure_f1_f7_remembered_cut_and_f10_are_suppressed_while_closed(self) -> None:
        dead_worker = _worker(
            last_activity_at=_ts("2026-12-06T10:01:23Z"),
            updated_at=_ts("2026-12-06T10:01:27Z"),
            last_turn=TurnSnapshot(
                id="turn-dead",
                state="failed",
                started_at=_ts("2026-12-06T09:55:00Z"),
                completed_at=_ts("2026-12-06T09:58:00Z"),
                error="Internal error: OpenCode server is unavailable",
            ),
            last_turn_reply="unanswered",
            last_turn_asked_at=_ts("2026-12-06T09:55:00Z"),
        )
        cut_key = f"f7:{PROJECT}:{WORKER}:turn-cut"
        baseline = Baseline(
            sessions=frozenset({(PROJECT, ORCH), (PROJECT, WORKER)}),
            cuts={
                cut_key: CutMemo(
                    project_id=PROJECT,
                    session_id=WORKER,
                    summary="corte previo",
                    cut_at=_ts("2026-12-06T10:00:00Z"),
                )
            },
        )
        hechos = _run_detect(
            workers=(dead_worker,),
            baseline=baseline,
            f1_anchors={WORKER: _ts("2026-12-06T09:50:00Z")},
            captured_at=_ts("2026-12-06T10:05:00Z"),
        )
        self.assertEqual([h.kind for h in hechos], ["F11_project_closed"])


class TestClosureAndViewAgreeOnUnreadablePrs(unittest.TestCase):
    """F11 and `View.of` read the same `Foto.pr_unreadable_projects()` policy."""

    def test_a_prs_gap_or_failed_repo_blocks_f11_exactly_like_view(self) -> None:
        from timbre import TickConfig
        from timbre.decide import View

        cases = {
            "readable": ((), ()),
            "failed repo": ((REPO,), ()),
            "failed repo, other case": ((REPO.upper(),), ()),
            "prs gap": ((), (PROJECT,)),
        }
        for label, (failed, gap_projects) in cases.items():
            with self.subTest(case=label):
                gaps = tuple(
                    ReadGap(
                        scope=GapScope.PRS,
                        command="gh pr list",
                        fault="transient",
                        detail="timeout",
                        project_ids=(pid,),
                    )
                    for pid in gap_projects
                )
                foto = _make_foto(
                    _ts("2026-12-06T12:04:00Z"),
                    projects=(ProjectInfo(id=PROJECT, github_repo=REPO),),
                    sessions=(_orch(closure=_closure()), _worker()),
                )
                foto = replace(foto, failed_gh_repos=failed, gaps=gaps)

                view = View.of(foto, TickConfig())
                kinds = [h.kind for h in detect(foto).hechos]

                self.assertEqual(PROJECT in view.pr_frozen, "F11_project_closed" not in kinds)
                if label == "readable":
                    self.assertEqual(kinds, ["F11_project_closed"])
                else:
                    self.assertIn("F5_stalled_2h", kinds)


if __name__ == "__main__":
    unittest.main()
