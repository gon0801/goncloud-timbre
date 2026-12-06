"""Reports, new workers, CI facts with their PR number and the Spanish summaries."""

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
from timbre.guard import CmdResult
from timbre.models import KINDS

import sys

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.detector_fixtures import *  # noqa: E402,F401,F403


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
        hechos = detect(self._foto("2026-11-24T17:45:01Z", reports=reports)).hechos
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
        hechos = detect(self._foto(
                "2026-11-24T18:29:01Z",
                orch=self._orch("2026-11-24T18:28:23Z"),
                worker=self._worker("2026-11-24T18:26:24.8092607Z"),
                reports=reports,
            )).hechos
        self.assertEqual(hechos, ())

    def test_the_same_report_keeps_the_same_key_while_it_waits(self) -> None:
        reports = (
            self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z"),
        )
        first = detect(self._foto("2026-11-24T17:45:01Z", reports=reports)).hechos
        later = detect(self._foto("2026-11-24T17:52:01Z", reports=reports)).hechos
        self.assertEqual([h.fact_key for h in first], [h.fact_key for h in later])

    def test_two_reports_in_one_tick_are_one_fact_keyed_by_the_newest(self) -> None:
        reports = (
            self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z"),
            self._report("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b", "2026-11-24T17:44:15.6168078Z"),
        )
        hechos = detect(self._foto("2026-11-24T17:45:01Z", reports=reports)).hechos
        self.assertEqual([h.kind for h in hechos], ["F8_worker_report"])
        self.assertTrue(hechos[0].fact_key.endswith("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b"))
        self.assertIn("2 reportes sin entregar", hechos[0].summary)
        self.assertIn("el último 2026-11-24T17:44:15Z", hechos[0].summary)

    def test_a_new_report_after_a_delivered_one_sounds_again(self) -> None:
        old = self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z")
        new = self._report("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b", "2026-11-24T17:44:15.6168078Z")
        self.assertNotEqual(
            detect(self._foto("2026-11-24T17:43:20Z", reports=(old,))).hechos[0].fact_key,
            detect(self._foto("2026-11-24T17:45:01Z", reports=(old, new))).hechos[0].fact_key,
        )

    def test_a_terminated_worker_report_is_news(self) -> None:
        # The worker can report done and be terminated before the next tick.
        reports = (
            self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z"),
        )
        hechos = detect(self._foto(
                "2026-11-24T17:45:01Z",
                worker=self._worker(is_terminated=True),
                reports=reports,
            )).hechos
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
        hechos = detect(self._foto("2026-11-24T17:19:01Z", orch=orch, reports=(report,))).hechos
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
        hechos = detect(self._foto("2026-11-24T18:29:01Z", orch=orch, reports=(report,))).hechos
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
            detect(self._foto("2026-11-24T17:45:01Z", reports=(checkpoint,))).hechos, ()
        )

    def test_the_notice_fits_the_message_cap_with_production_ids(self) -> None:
        reports = (
            self._report("rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64", "2026-11-24T17:42:32.575454Z"),
            self._report("rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b", "2026-11-24T17:44:15.6168078Z"),
        )
        hecho = detect(self._foto("2026-11-24T17:45:01Z", reports=reports)).hechos[0]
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

        hechos = detect(curr, baseline=Baseline.from_foto(prev)).hechos

        self.assertEqual([h.kind for h in hechos], ["F9_worker_new"])
        self.assertEqual(hechos[0].session_id, "orbit-3")
        self.assertEqual(hechos[0].orchestrator_id, "orbit-1")
        self.assertEqual(hechos[0].target, "orchestrator")
        self.assertIn("ao session get orbit-3 --transcript 40", hechos[0].summary)
        self.assertIn("Compuerta de plan", hechos[0].summary)

        later = self._foto(120, self._orch(), self._worker("orbit-2"), self._worker("orbit-3"))
        self.assertEqual(detect(later, baseline=Baseline.from_foto(curr)).hechos, ())

    def test_without_a_previous_foto_no_worker_counts_as_new(self) -> None:
        curr = self._foto(60, self._orch(), self._worker("orbit-2"), self._worker("orbit-3"))
        self.assertEqual(detect(curr).hechos, ())

    def test_a_new_coordinator_or_a_dead_worker_is_not_announced(self) -> None:
        prev = self._foto(0, self._orch())
        curr = self._foto(
            60,
            self._orch(),
            self._orch("orbit-9"),
            self._worker("orbit-4", is_terminated=True),
        )
        self.assertEqual(detect(curr, baseline=Baseline.from_foto(prev)).hechos, ())

    def test_the_notice_keeps_its_action_whole_under_the_cap(self) -> None:
        long_id = "goncloud-orbit-temporada-invierno-" + "x" * 30
        prev = self._foto(0, self._orch())
        curr = self._foto(60, self._orch(), self._worker(long_id))
        (hecho,) = detect(curr, baseline=Baseline.from_foto(prev)).hechos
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
        hechos = detect(foto(t1, "passing", newcomer), baseline=Baseline.from_foto(foto(t0, "pending"))).hechos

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
        hechos = detect(self._foto(self.t1, "passing"), baseline=Baseline.from_foto(self._foto(self.t0, "pending"))).hechos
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
        hechos = detect(self._foto(late, "passing", **long), baseline=Baseline.from_foto(self._foto(self.t0, "pending", **long))).hechos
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

                    hechos = detect(foto(self.t0 + timedelta(seconds=1001), state), baseline=Baseline.from_foto(foto(self.t0, "pending"))).hechos
                    self.assertEqual([h.kind for h in hechos], ["F1_worker_idle", "F2_ci_done"])
                    spanish = plan(hechos)
                    self.assertEqual(spanish, plan(tuple(english(h) for h in hechos)))
                    shapes.add(len(spanish))
        # Short ids share one notice, long ones split in two: the cap was crossed.
        self.assertEqual(shapes, {1, 2})


class _CountingFoto:
    """A real Foto that counts how often the detector asks for its pending reports."""

    def __init__(self, foto: Foto) -> None:
        self._foto = foto
        self.pending_report_reads = 0

    def __getattr__(self, name: str):
        if name == "pending_reports":
            self.pending_report_reads += 1
        return getattr(self._foto, name)


class TestReportsBySessionIsBuiltOnce(unittest.TestCase):
    """F8 and F10 read the index `_projects` built, not the Foto's report tuple."""

    def test_the_tick_reads_pending_reports_once_however_many_rules_ask(self) -> None:
        project = "proj-10"
        orch = _session(
            "orch-1",
            project,
            role="orchestrator",
            status="idle",
            activity="idle",
            last_activity_at=_ts("2026-12-06T11:55:00Z"),
        )
        worker = _session(
            "w-1",
            project,
            role="worker",
            last_activity_at=_ts("2026-12-06T11:50:00Z"),
        )
        reports = (
            PendingReport("rpt-1", "w-1", project, "needs_input", _ts("2026-12-06T11:56:00Z")),
        )
        foto = _make_foto(
            _ts("2026-12-06T12:00:00Z"),
            projects=(ProjectInfo(id=project, github_repo=None),),
            sessions=(orch, worker),
            pending_reports=reports,
        )
        counted = _CountingFoto(foto)

        hechos = detect(counted).hechos  # type: ignore[arg-type]

        self.assertEqual([h.kind for h in hechos], ["F8_worker_report"])
        self.assertEqual(counted.pending_report_reads, 1)


if __name__ == "__main__":
    unittest.main()
