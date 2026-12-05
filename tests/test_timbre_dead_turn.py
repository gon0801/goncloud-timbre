"""The dead worker of 2026-12-05, end to end through `run_tick`.

The worker reasoned once (11:16:21Z), its turn failed at 11:17:27Z, and the
coordinator moved afterwards. F10 wakes the coordinator at the first tick that
reaches 120 seconds, answers the worker's F1, and never replaces its F8.
"""

from __future__ import annotations

from datetime import datetime
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from typing import Any

from timbre.cli import main
from timbre.lector import read_foto
from timbre.models import Foto, format_utc_timestamp, parse_utc_timestamp
from timbre.tick import TickConfig, run_tick

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.timbre_fixtures import (  # noqa: E402
    FakeAoWorld,
    FakeNotifier,
    _make_ao_session_json,
    _utc,
    _write_reports_db,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ao_0158_session_get_60_dead_turn.json"
PROJECT = "proj-9"
ORCH = "proj-9-1"
WORKER = "sess-26"
TURN = "turn-1"


def _ts(raw: str) -> datetime:
    return parse_utc_timestamp(raw)


def _report_row(created_at: str, *, report_id: str = "rpt-1") -> tuple[str, str, str, str, str, str]:
    return (report_id, WORKER, PROJECT, "needs_input", created_at, "pending")


class TestTheDeadWorkerOf20261205(unittest.TestCase):
    def setUp(self) -> None:
        self.payload: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def _world(
        self,
        *,
        payload: dict[str, Any] | None = None,
        data_dir: Path | None = None,
        worker_activity: str = "idle",
        worker_last_at: datetime = _ts("2026-12-05T11:16:21Z"),
        orch_last_at: datetime = _ts("2026-12-05T11:17:00Z"),
        orch_turns: list[dict[str, Any]] | None = None,
    ) -> FakeAoWorld:
        return FakeAoWorld(
            ao_version="0.15.8",
            projects=[{"id": PROJECT, "repo": None}],
            sessions=[
                _make_ao_session_json(
                    session_id=ORCH,
                    project_id=PROJECT,
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=orch_last_at,
                ),
                _make_ao_session_json(
                    session_id=WORKER,
                    project_id=PROJECT,
                    role="worker",
                    activity=worker_activity,
                    last_activity_at=worker_last_at,
                ),
            ],
            transcripts_by_session={WORKER: payload or self.payload},
            turns_by_session={ORCH: orch_turns} if orch_turns is not None else None,
            data_dir=str(data_dir) if data_dir is not None else None,
        )

    def _orch_turn(self, started: datetime) -> list[dict[str, Any]]:
        return [
            {
                "id": "turn-orch",
                "state": "completed",
                "requestedAt": format_utc_timestamp(started),
                "startedAt": format_utc_timestamp(started),
                "completedAt": format_utc_timestamp(_ts("2026-12-05T11:17:00Z")),
            }
        ]

    def _completed_payload(self) -> dict[str, Any]:
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["turns"] = [
            {
                "id": TURN,
                "state": "completed",
                "requestedAt": "2026-12-05T11:16:15Z",
                "startedAt": "2026-12-05T11:16:15Z",
                "completedAt": "2026-12-05T11:17:27Z",
            }
        ]
        payload["transcript"]["entries"] = [
            {
                "clientMessageId": "<redactado>",
                "createdAt": "2026-12-05T11:16:15Z",
                "id": "id-2",
                "kind": "message",
                "origin": "automation",
                "role": "user",
                "sequence": 356,
                "text": "<redactado>",
                "turnId": TURN,
            },
            {
                "activityKind": "reasoning",
                "createdAt": "2026-12-05T11:16:21Z",
                "id": "id-4",
                "kind": "activity",
                "sequence": 358,
                "summary": "<redactado>",
                "turnId": TURN,
            },
        ]
        return payload

    def _tick(
        self,
        state_dir: Path,
        world: FakeAoWorld,
        at: datetime,
        *,
        notifier: FakeNotifier | None = None,
        config: TickConfig = TickConfig(),
    ):
        return run_tick(
            state_dir=state_dir,
            machine="Gon-PC",
            runner=world,
            notifier=notifier or FakeNotifier(),
            ao_bin="ao",
            config=config,
            now=lambda: at,
        )

    def _sent_kinds(self, world: FakeAoWorld) -> list[str]:
        return [
            call[call.index("--message") + 1].split(" ", 2)[1]
            for call in world.send_calls
        ]

    def test_the_worker_that_died_without_a_reply_wakes_the_coordinator_in_minutes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._world()
            notifier = FakeNotifier()
            self.assertEqual(
                self._tick(state_dir, world, _ts("2026-12-05T11:19:26Z"), notifier=notifier).status,
                "ok",
            )
            self.assertEqual(world.send_calls, [])

            report = self._tick(state_dir, world, _ts("2026-12-05T11:19:27Z"), notifier=notifier)
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            sent = world.send_calls[0]
            self.assertEqual(sent[sent.index("--session") + 1], ORCH)
            message = sent[sent.index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F10_worker_dead"), message)
            self.assertIn(WORKER, message)
            self.assertIn("2026-12-05T11:17:27Z", message)
            self.assertIn(f"ao session get {WORKER} --transcript 20", message)
            self.assertIn("sin cambiar de modelo", message)
            self.assertLessEqual(len(message), 400)
            self.assertEqual(notifier.messages, [])

            second = self._tick(state_dir, world, _ts("2026-12-05T11:20:00Z"), notifier=notifier)
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.send_calls), 1)

    def test_a_completed_turn_without_a_reply_and_a_later_report_delivers_the_f8_not_f10(
        self,
    ) -> None:
        # Control: the same worker without the report is the F10 episode.
        with tempfile.TemporaryDirectory() as td:
            world = self._world(
                payload=self._completed_payload(),
                orch_turns=self._orch_turn(_ts("2026-12-05T11:16:00Z")),
            )
            self._tick(Path(td) / "state", world, _ts("2026-12-05T11:19:27Z"))
            self.assertEqual(self._sent_kinds(world), ["F10_worker_dead"])

        # With the worker's own report after the request, F10 stays silent and the
        # only send is that report's F8.
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(ao_dir / "ao.db", [_report_row("2026-12-05 11:16:21 +0000 UTC")])
            world = self._world(
                payload=self._completed_payload(),
                data_dir=ao_dir,
                orch_turns=self._orch_turn(_ts("2026-12-05T11:16:00Z")),
            )
            report = self._tick(Path(td) / "state", world, _ts("2026-12-05T11:19:27Z"))
            self.assertEqual(report.status, "ok")
            self.assertEqual(self._sent_kinds(world), ["F8_worker_report"])
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertIn(WORKER, message)
            self.assertNotIn("F10_worker_dead", message)

    def test_a_posterior_report_the_coordinator_already_saw_keeps_f10_silent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(ao_dir / "ao.db", [_report_row("2026-12-05 11:16:21 +0000 UTC")])
            world = self._world(payload=self._completed_payload(), data_dir=ao_dir)
            report = self._tick(Path(td) / "state", world, _ts("2026-12-05T11:19:27Z"))
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.send_calls, [])

    def test_a_failed_turn_with_an_older_unseen_report_sounds_f10_and_f8_separately(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(ao_dir / "ao.db", [_report_row("2026-12-05 11:10:00 +0000 UTC")])
            world = self._world(data_dir=ao_dir, orch_last_at=_ts("2026-12-05T11:05:00Z"))
            report = self._tick(Path(td) / "state", world, _ts("2026-12-05T11:19:27Z"))
            self.assertEqual(report.status, "ok")
            self.assertEqual(
                sorted(self._sent_kinds(world)), ["F10_worker_dead", "F8_worker_report"]
            )

    def test_a_failed_turn_with_a_report_before_it_ended_wakes_the_coordinator_once(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(ao_dir / "ao.db", [_report_row("2026-12-05 11:16:21 +0000 UTC")])
            state_dir = Path(td) / "state"
            world = self._world(
                data_dir=ao_dir,
                orch_turns=self._orch_turn(_ts("2026-12-05T11:16:30Z")),
            )
            notifier = FakeNotifier()
            self.assertEqual(
                self._tick(state_dir, world, _ts("2026-12-05T11:19:26Z"), notifier=notifier).status,
                "ok",
            )
            self.assertEqual(world.send_calls, [])
            report = self._tick(
                state_dir, world, _ts("2026-12-05T11:19:27Z"), notifier=notifier
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(self._sent_kinds(world), ["F10_worker_dead"])
            self.assertEqual(notifier.messages, [])
            self._tick(state_dir, world, _ts("2026-12-05T11:21:00Z"), notifier=notifier)
            self.assertEqual(len(world.send_calls), 1)

    def test_a_dead_worker_with_unreadable_reports_waits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            (ao_dir / "ao.db").write_text("not a database", encoding="utf-8")
            state_dir = Path(td) / "state"
            world = self._world(data_dir=ao_dir)
            report = self._tick(state_dir, world, _ts("2026-12-05T11:19:27Z"))
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.send_calls, [])
            events = (state_dir / "events.jsonl").read_text(encoding="utf-8")
            self.assertIn("reports_unreadable", events)

    def test_the_coordinator_hears_it_once_where_f1_would_also_sound(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._world(
                worker_last_at=_ts("2026-12-05T11:17:27Z"),
                orch_last_at=_ts("2026-12-05T11:16:00Z"),
            )
            self._tick(state_dir, world, _ts("2026-12-05T11:19:27Z"))
            self.assertEqual(self._sent_kinds(world), ["F10_worker_dead"])
            self._tick(state_dir, world, _ts("2026-12-05T11:21:00Z"))
            self.assertEqual(len(world.send_calls), 1)
            marks = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["sent_keys"]
            mark = marks[f"f10:{PROJECT}:{WORKER}:{TURN}"]
            self.assertEqual(mark["spoken_for"], [f"f1:{PROJECT}:{WORKER}:2026-12-05T11:17:27Z"])

    def test_the_tick_reads_ao_the_same_number_of_times_as_before(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            world = self._world()
            self._tick(Path(td), world, _ts("2026-12-05T11:19:27Z"))
            worker_reads = [
                call for call in world.all_calls
                if call[1:4] == ["session", "get", WORKER] and call[5] == "60"
            ]
            self.assertEqual(len(worker_reads), 1)
            cap_zero = [
                call for call in world.all_calls
                if call[1:4] == ["session", "get", WORKER] and call[7] == "0"
            ]
            self.assertEqual(cap_zero, [])

    def test_a_resumed_worker_cancels_the_notice(self) -> None:
        resumed = json.loads(json.dumps(self.payload))
        resumed["transcript"]["turns"] = [
            {
                "id": "turn-2",
                "state": "running",
                "requestedAt": "2026-12-05T11:18:00Z",
                "startedAt": "2026-12-05T11:18:00Z",
                "completedAt": None,
            }
        ]
        resumed["transcript"]["entries"] = [
            {
                "activityKind": "reasoning",
                "createdAt": "2026-12-05T11:18:00Z",
                "id": "id-5",
                "kind": "activity",
                "sequence": 359,
                "summary": "<redactado>",
                "turnId": "turn-2",
            }
        ]
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            self._tick(state_dir, self._world(), _ts("2026-12-05T11:19:26Z"))
            world = self._world(payload=resumed)
            self._tick(state_dir, world, _ts("2026-12-05T11:19:27Z"))
            self.assertEqual(world.send_calls, [])

    def test_the_dry_run_announces_the_send_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._world()
            report = self._tick(
                state_dir,
                world,
                _ts("2026-12-05T11:19:27Z"),
                config=TickConfig(dry_run=True),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.send_calls, [])
            self.assertEqual(report.actions[0]["event"], "dry_run_ao_send")
            self.assertEqual(report.actions[0]["orch_id"], ORCH)
            self.assertEqual(report.actions[0]["kind"], "F10_worker_dead")
            self.assertFalse((state_dir / "state.json").exists())

    def test_the_preview_of_detect_shows_the_same_send(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            world = self._world()
            outcome = read_foto(
                runner=world,
                ao_bin="ao",
                now=lambda: _ts("2026-12-05T11:19:27Z"),
            )
            foto = outcome.foto  # type: ignore[attr-defined]
            self.assertIsInstance(foto, Foto)
            foto_path = Path(td) / "foto.json"
            foto_path.write_text(json.dumps(foto.to_dict()), encoding="utf-8")
            out = io.StringIO()
            code = main(
                ["detect", "--foto", str(foto_path), "--state-dir", str(state_dir), "--json"],
                runner=world,
                ao_bin="ao",
                stdout=out,
            )
            self.assertEqual(code, 0)
            printed = out.getvalue()
            self.assertIn("dry_run_ao_send", printed)
            self.assertIn("F10_worker_dead", printed)

    def test_a_queued_sibling_neither_hides_the_dead_turn_nor_breaks_the_tick(self) -> None:
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["turns"].append(
            {
                "id": "turn-2",
                "state": "queued",
                "requestedAt": "2026-12-05T11:16:15Z",
            }
        )
        with tempfile.TemporaryDirectory() as td:
            world = self._world(payload=payload)
            report = self._tick(Path(td), world, _ts("2026-12-05T11:19:27Z"))
            self.assertEqual(report.status, "ok")
            self.assertEqual(self._sent_kinds(world), ["F10_worker_dead"])


if __name__ == "__main__":
    unittest.main()
