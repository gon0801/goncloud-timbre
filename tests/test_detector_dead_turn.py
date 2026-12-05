"""F10: a live idle worker whose last turn ended without its own reply.

`detect` is the entry point. Each case builds the real `SessionSnapshot` the reader
hands over, including `last_turn_reply`, and asserts the literal fact key and the
moment it appears. The 2026-12-05 stop is the reference: turn `03be62` for
`proj-caso-26` failed at 11:17:27Z after a single reasoning entry.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path
import sys
import unittest

from timbre import (
    DetectorConfig,
    Hecho,
    PendingReport,
    ProjectInfo,
    SessionSnapshot,
    TurnSnapshot,
    detect,
    parse_utc_timestamp,
)

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.detector_fixtures import _make_foto, _session  # noqa: E402

PROJECT = "proj-caso"
ORCH = "proj-caso-1"
WORKER = "proj-caso-26"
TURN = "turn-dead"
INTERNAL_ERROR = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: OpenCode server '
    'is unavailable","data":{"ao.persistentEventId":"acp-host:0","providerData":'
    '{"errorName":"ServerUnavailable"}}}'
)
CUT_ERROR = (
    'ACP session/prompt: {"code":-32603,"message":"provider stopped responding: '
    'no ACP output for 15m0s; failing the stalled prompt"}'
)
QUOTA_ERROR = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit reached '
    'for 5 hour. Your limit will reset at 2026-12-05 19:04:11"}'
)


def _ts(raw: str) -> datetime:
    return parse_utc_timestamp(raw)


ASKED_AT = _ts("2026-12-05T11:16:15Z")
ENDED_AT = _ts("2026-12-05T11:17:27Z")


def _turn(
    state: str = "failed",
    *,
    started_at: datetime = ASKED_AT,
    completed_at: datetime | None = ENDED_AT,
    error: str | None = INTERNAL_ERROR,
) -> TurnSnapshot:
    return TurnSnapshot(
        id=TURN,
        state=state,  # type: ignore[arg-type]
        started_at=started_at,
        completed_at=completed_at,
        error=error,
    )


def _orch(last_activity_at: datetime = _ts("2026-12-05T11:17:00Z")) -> SessionSnapshot:
    return _session(
        ORCH,
        PROJECT,
        role="orchestrator",
        status="working",
        activity="idle",
        last_activity_at=last_activity_at,
    )


def _worker(
    turn: TurnSnapshot | None = None,
    *,
    reply: str = "unanswered",
    asked_at: datetime | None = ASKED_AT,
    last_activity_at: datetime = _ts("2026-12-05T11:16:21Z"),
    **overrides: object,
) -> SessionSnapshot:
    worker = replace(
        _session(
            WORKER,
            PROJECT,
            status="working",
            activity="idle",
            last_activity_at=last_activity_at,
        ),
        last_turn=turn if turn is not None else _turn(),
        last_turn_reply=reply,  # type: ignore[arg-type]
        last_turn_asked_at=asked_at,
    )
    return replace(worker, **overrides)  # type: ignore[arg-type]


def _report(
    created_at: datetime,
    *,
    state: str = "needs_input",
    report_id: str = "rpt-1",
) -> PendingReport:
    return PendingReport(
        id=report_id,
        session_id=WORKER,
        project_id=PROJECT,
        state=state,
        created_at=created_at,
    )


def _detect(
    worker: SessionSnapshot,
    captured_at: datetime,
    *,
    reports: tuple[PendingReport, ...] = (),
    reports_error: str | None = None,
    orch: SessionSnapshot | None = None,
) -> tuple[Hecho, ...]:
    foto = _make_foto(
        captured_at,
        projects=(ProjectInfo(id=PROJECT, github_repo=None),),
        sessions=(orch or _orch(), worker),
        pending_reports=reports,
    )
    if reports_error is not None:
        foto = replace(foto, reports_error=reports_error)
    return detect(foto).hechos


class TestDeadTurn(unittest.TestCase):
    def test_the_dead_worker_of_20261205_is_a_fact_at_the_first_tick_past_the_grace(
        self,
    ) -> None:
        self.assertEqual(_detect(_worker(), _ts("2026-12-05T11:19:26Z")), ())
        hechos = _detect(_worker(), _ts("2026-12-05T11:19:27Z"))
        self.assertEqual([h.kind for h in hechos], ["F10_worker_dead"])
        hecho = hechos[0]
        self.assertEqual(hecho.fact_key, f"f10:{PROJECT}:{WORKER}:{TURN}")
        self.assertEqual(hecho.project_id, PROJECT)
        self.assertEqual(hecho.target, "orchestrator")
        self.assertEqual(hecho.orchestrator_id, ORCH)
        self.assertEqual(hecho.event_at, ENDED_AT)
        self.assertIn("falló", hecho.summary)
        self.assertIn("2026-12-05T11:17:27Z", hecho.summary)
        self.assertIn("OpenCode server is unavailable", hecho.summary)
        self.assertIn(f"ao session get {WORKER} --transcript 20", hecho.summary)
        self.assertIn("sin cambiar de modelo", hecho.summary)
        self.assertLessEqual(len(hecho.summary), 400)

    def test_a_completed_turn_without_a_reply_is_dead(self) -> None:
        worker = _worker(_turn("completed", error=None))
        hechos = _detect(worker, _ts("2026-12-05T11:19:27Z"))
        self.assertEqual([h.kind for h in hechos], ["F10_worker_dead"])
        self.assertIn("terminó sin respuesta propia", hechos[0].summary)

    def test_a_completed_turn_with_a_later_report_is_not_f10(self) -> None:
        worker = _worker(_turn("completed", error=None))
        hechos = _detect(
            worker,
            _ts("2026-12-05T11:19:27Z"),
            reports=(_report(_ts("2026-12-05T11:16:21Z")),),
            orch=_orch(_ts("2026-12-05T11:16:00Z")),
        )
        kinds = [h.kind for h in hechos]
        self.assertNotIn("F10_worker_dead", kinds)
        self.assertIn("F8_worker_report", kinds)

    def test_a_worker_that_reported_after_the_turn_is_not_f10(self) -> None:
        worker = _worker(_turn("completed", error=None))
        hechos = _detect(
            worker,
            _ts("2026-12-05T11:19:27Z"),
            reports=(_report(_ts("2026-12-05T11:16:21Z")),),
        )
        self.assertEqual(hechos, ())

    def test_a_dead_worker_with_unreadable_reports_does_not_sound(self) -> None:
        hechos = _detect(
            _worker(),
            _ts("2026-12-05T11:19:27Z"),
            reports_error="database locked",
        )
        self.assertNotIn("F10_worker_dead", [h.kind for h in hechos])

    def test_a_future_dated_report_keeps_f10_silent(self) -> None:
        hechos = _detect(
            _worker(),
            _ts("2026-12-05T11:19:27Z"),
            reports=(_report(_ts("2026-12-05T11:20:00Z")),),
        )
        self.assertNotIn("F10_worker_dead", [h.kind for h in hechos])

    def test_a_failed_turn_with_an_older_report_is_still_f10(self) -> None:
        hechos = _detect(
            _worker(),
            _ts("2026-12-05T11:19:27Z"),
            reports=(_report(_ts("2026-12-05T11:10:00Z")),),
            orch=_orch(_ts("2026-12-05T11:05:00Z")),
        )
        kinds = sorted(h.kind for h in hechos)
        self.assertEqual(kinds, ["F10_worker_dead", "F8_worker_report"])

    def test_a_failed_turn_with_a_report_before_it_ended_still_sounds(self) -> None:
        # Round 2 of the plan: request 11:16:15Z, report 11:16:21Z (before the end
        # and already seen), failure 11:17:27Z. The report proves life while the
        # turn ran, not life past the failure.
        self.assertEqual(
            _detect(
                _worker(),
                _ts("2026-12-05T11:19:26Z"),
                reports=(_report(_ts("2026-12-05T11:16:21Z")),),
            ),
            (),
        )
        hechos = _detect(
            _worker(),
            _ts("2026-12-05T11:19:27Z"),
            reports=(_report(_ts("2026-12-05T11:16:21Z")),),
        )
        self.assertEqual([h.kind for h in hechos], ["F10_worker_dead"])

    def test_a_failed_turn_that_reported_after_ending_is_not_f10(self) -> None:
        hechos = _detect(
            _worker(),
            _ts("2026-12-05T11:19:27Z"),
            reports=(_report(_ts("2026-12-05T11:17:30Z")),),
        )
        self.assertNotIn("F10_worker_dead", [h.kind for h in hechos])

    def test_a_failed_turn_that_answered_is_not_dead(self) -> None:
        hechos = _detect(
            _worker(_turn(), reply="answered"),
            _ts("2026-12-05T11:19:27Z"),
        )
        self.assertNotIn("F10_worker_dead", [h.kind for h in hechos])

    def test_a_cut_turn_is_f7_and_never_f10(self) -> None:
        hechos = _detect(
            _worker(_turn(error=CUT_ERROR)),
            _ts("2026-12-05T11:19:27Z"),
        )
        kinds = [h.kind for h in hechos]
        self.assertEqual(kinds, ["F7_turn_cut"])

    def test_a_provider_stop_is_never_f10(self) -> None:
        hechos = _detect(
            _worker(_turn(error=QUOTA_ERROR)),
            _ts("2026-12-05T11:19:27Z"),
        )
        self.assertNotIn("F10_worker_dead", [h.kind for h in hechos])

    def test_a_running_successor_or_a_busy_worker_is_not_dead(self) -> None:
        successor = _turn("running", completed_at=None, error=None)
        with_open_turn = _worker(open_turn=successor)
        self.assertNotIn(
            "F10_worker_dead", [h.kind for h in _detect(with_open_turn, _ts("2026-12-05T11:19:27Z"))]
        )
        busy = _worker(activity="active")
        self.assertNotIn(
            "F10_worker_dead", [h.kind for h in _detect(busy, _ts("2026-12-05T11:19:27Z"))]
        )

    def test_a_terminated_or_merged_worker_is_not_dead(self) -> None:
        terminated = _worker(is_terminated=True)
        self.assertNotIn(
            "F10_worker_dead", [h.kind for h in _detect(terminated, _ts("2026-12-05T11:19:27Z"))]
        )
        merged = _worker(status="merged")
        self.assertNotIn(
            "F10_worker_dead", [h.kind for h in _detect(merged, _ts("2026-12-05T11:19:27Z"))]
        )

    def test_a_waiting_input_worker_is_not_dead(self) -> None:
        worker = _worker(activity="waiting_input")
        self.assertNotIn(
            "F10_worker_dead", [h.kind for h in _detect(worker, _ts("2026-12-05T11:19:27Z"))]
        )

    def test_a_dead_worker_that_f1_would_wake_gets_only_the_f10(self) -> None:
        # The worker is newer than the coordinator, so F1 alone would sound. F10
        # runs first and marks it: one notice for the same stop.
        worker = _worker(last_activity_at=ENDED_AT)
        hechos = _detect(worker, _ts("2026-12-05T11:19:27Z"), orch=_orch(_ts("2026-12-05T11:00:00Z")))
        self.assertEqual([h.kind for h in hechos], ["F10_worker_dead"])

    def test_each_dead_turn_is_one_episode(self) -> None:
        first = _detect(_worker(), _ts("2026-12-05T11:19:27Z"))
        second = _detect(_worker(), _ts("2026-12-05T11:25:00Z"))
        self.assertEqual(first[0].fact_key, second[0].fact_key)

    def test_a_failed_turn_without_completed_at_is_dated_from_its_start(self) -> None:
        worker = _worker(_turn(completed_at=None, started_at=ENDED_AT))
        self.assertEqual(_detect(worker, _ts("2026-12-05T11:19:26Z")), ())
        hechos = _detect(worker, _ts("2026-12-05T11:19:27Z"))
        self.assertEqual([h.kind for h in hechos], ["F10_worker_dead"])
        self.assertEqual(hechos[0].event_at, ENDED_AT)

    def test_a_clock_jump_forward_sounds_once(self) -> None:
        hechos = _detect(_worker(), _ts("2026-12-05T12:00:00Z"))
        self.assertEqual([h.kind for h in hechos], ["F10_worker_dead"])
        later = _detect(_worker(), _ts("2026-12-05T13:00:00Z"))
        self.assertEqual(later[0].fact_key, hechos[0].fact_key)
