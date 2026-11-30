"""A hung turn and a cut turn: one fact per episode and the first tick past the threshold."""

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
        return detect(foto).hechos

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
        self.assertEqual(detect(foto).hechos, ())
        hechos = detect(foto, config=DetectorConfig(worker_stall_seconds=60)).hechos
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


if __name__ == "__main__":
    unittest.main()
