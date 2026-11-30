"""F6 never claims silence it could not see; reports AO never delivered are news."""

from __future__ import annotations

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from typing import Any

from timbre.autostart import (
    install_autostart,
    render_macos_plist,
    render_windows_schtasks_args,
    render_windows_uninstall_args,
    uninstall_autostart,
)
from timbre.cli import EXIT_CLI_CONTRACT_ERROR, EXIT_OK, main
from timbre.decide import fact_client_message_id, format_timbre_message
from timbre.delivery import NotifyResult
from timbre.guard import ActionGuard, LockViolationError, build_ssh_telegram_argv as _build_ssh_telegram_argv
from timbre.lector import CmdResult
from timbre.models import Hecho, SessionSnapshot, format_utc_timestamp, parse_utc_timestamp
from timbre.ledger import Ledger, QueuedAlert, WakeCheck
from timbre.tick import TickConfig, TickReport, run_tick
from timbre.quota import QuotaWait
from timbre.store import (
    OsLock,
    SilenceStore,
    atomic_write_json,
    default_state_dir,
)

import sys

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.timbre_fixtures import *  # noqa: E402,F401,F403


class TestTheFalseSilenceOf20261124(unittest.TestCase):
    """2026-11-24 14:23:01Z: F6 said "no output" while the transcript had 14:22:44Z.

    The 20-message window ended on two injected review prompts, and the reader
    counted only worker output, so it saw an empty window and fell back to the
    turn's start. The fixtures keep the real window shapes, redacted.
    """

    FIXTURES = Path(__file__).resolve().parent / "fixtures"
    TICK_AT = _utc(2026, 11, 24, 14, 23, 1)

    def _world(self, fixture: str) -> FakeAoWorld:
        payload = json.loads((self.FIXTURES / fixture).read_text(encoding="utf-8"))
        session_id = payload["session"]["id"]
        project_id = payload["session"]["projectId"]
        return FakeAoWorld(
            ao_version="0.15.3",
            projects=[{"id": project_id, "repo": None}],
            sessions=[
                _make_ao_session_json(
                    session_id="goncloud-orbit-32",
                    project_id=project_id,
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=_utc(2026, 11, 24, 14, 18, 0),
                ),
                _make_ao_session_json(
                    session_id=session_id,
                    project_id=project_id,
                    role="worker",
                    activity="active",
                    last_activity_at=_utc(2026, 11, 24, 14, 22, 55),
                ),
            ],
            transcripts_by_session={session_id: payload},
        )

    def test_the_real_window_with_the_142244_entry_does_not_sound(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            world = self._world("ao_0153_session_get_60_boundary_after_22244.json")
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=Path(td),
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: self.TICK_AT,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.send_calls, [])
            self.assertEqual(notifier.messages, [])
            # The reader asks for a window wide enough to see it, with a cap that
            # keeps the whole provider quota error.
            get_calls = [c for c in world.all_calls if c[1:3] == ["session", "get"]]
            self.assertTrue(get_calls)
            self.assertEqual(get_calls[0][5], "60")
            self.assertEqual(get_calls[0][7], "400")

    def test_a_window_that_starts_after_the_turn_never_claims_no_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            world = self._world("ao_0153_session_get_60_only_injected_prompts.json")
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=Path(td),
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: self.TICK_AT,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(notifier.messages, [])
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F6_worker_hung"))
            self.assertIn("no puedo saber si avanza", message)
            self.assertIn("sin salida visible", message)
            self.assertNotIn("ninguna salida", message)
            self.assertIn("empezó el turno 2026-11-24T13:01:55Z", message)
            self.assertLessEqual(len(message), 400)


class TestTheReportThatNeverWokeAnyone(unittest.TestCase):
    """2026-11-24 17:44Z: two `needs_input` reports left nothing the timbre could see.

    Worker `goncloud-orbit-40` finished its only turn at 17:14:45.362816Z and kept
    working outside it; `ao.db` kept three reports pending (17:17:28, 17:42:32,
    17:44:15). The coordinator `goncloud-orbit-39` answered at 17:17:18Z and went
    idle. F1 compares AO's turn timestamps, so nothing fired until Hermes woke the
    coordinator by hand at 18:26Z: 42 minutes with the report already written.
    """

    PROJECT = "goncloud-orbit"
    ORCH = "goncloud-orbit-39"
    WORKER = "goncloud-orbit-40"
    REPORTS = [
        (
            "rpt_d8945793-0495-4cee-80da-fbf796a932f5",
            "goncloud-orbit-40",
            "goncloud-orbit",
            "needs_input",
            "2026-11-24 17:17:28.5892081 +0000 UTC",
            "pending",
        ),
        (
            "rpt_94574b08-8552-4ca4-85ce-b8bd2c60de64",
            "goncloud-orbit-40",
            "goncloud-orbit",
            "needs_input",
            "2026-11-24 17:42:32.575454 +0000 UTC",
            "pending",
        ),
        (
            "rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b",
            "goncloud-orbit-40",
            "goncloud-orbit",
            "needs_input",
            "2026-11-24 17:44:15.6168078 +0000 UTC",
            "pending",
        ),
    ]

    def _world(
        self,
        data_dir: Path,
        *,
        orch_activity: str = "idle",
        orch_last_at: datetime | None = None,
        worker_activity: str = "idle",
        worker_last_at: datetime | None = None,
    ) -> FakeAoWorld:
        return FakeAoWorld(
            ao_version="0.15.3",
            projects=[{"id": self.PROJECT, "repo": None}],
            sessions=[
                _make_ao_session_json(
                    session_id=self.ORCH,
                    project_id=self.PROJECT,
                    role="orchestrator",
                    activity=orch_activity,
                    last_activity_at=orch_last_at or _utc(2026, 11, 24, 17, 17, 18),
                ),
                _make_ao_session_json(
                    session_id=self.WORKER,
                    project_id=self.PROJECT,
                    role="worker",
                    activity=worker_activity,
                    last_activity_at=worker_last_at or _utc(2026, 11, 24, 17, 14, 45),
                ),
            ],
            data_dir=str(data_dir),
        )

    def test_the_real_1744_photo_wakes_the_coordinator_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(ao_dir / "ao.db", self.REPORTS)
            state_dir = Path(td) / "state"
            world = self._world(ao_dir)
            notifier = FakeNotifier()

            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 45, 1),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            sent = world.send_calls[0]
            self.assertEqual(sent[sent.index("--session") + 1], self.ORCH)
            message = sent[sent.index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F8_worker_report"), message)
            self.assertIn(self.WORKER, message)
            self.assertIn("3 reportes sin entregar", message)
            self.assertIn("2026-11-24T17:44:15Z", message)
            self.assertIn(f"ao session get {self.WORKER} --transcript 20", message)
            self.assertLessEqual(len(message), 400)
            self.assertEqual(notifier.messages, [])

            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 46, 1),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.send_calls), 1)

    def test_after_the_coordinators_turn_the_same_reports_stay_quiet(self) -> None:
        # 18:26Z: the coordinator ran a turn that finished at 18:28:23Z. The same
        # pending reports are older than that turn, so the coordinator saw them.
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(ao_dir / "ao.db", self.REPORTS)
            world = self._world(
                ao_dir,
                orch_last_at=_utc(2026, 11, 24, 18, 28, 23),
                worker_last_at=_utc(2026, 11, 24, 18, 26, 24),
            )
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=Path(td) / "state",
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 18, 29, 1),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.send_calls, [])
            self.assertEqual(notifier.messages, [])

    def test_two_reports_in_one_tick_send_one_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(ao_dir / "ao.db", self.REPORTS[1:])
            world = self._world(ao_dir)
            report = run_tick(
                state_dir=Path(td) / "state",
                machine="Gon-PC",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 45, 1),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertIn("2 reportes sin entregar", message)
            self.assertIn("el último 2026-11-24T17:44:15Z", message)

    def test_a_report_waiting_for_a_busy_coordinator_is_sent_when_it_goes_idle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(ao_dir / "ao.db", self.REPORTS)
            state_dir = Path(td) / "state"
            busy = self._world(ao_dir, orch_activity="active")
            run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=busy,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 45, 1),
            )
            self.assertEqual(busy.send_calls, [])

            idle = self._world(ao_dir)
            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=idle,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 46, 1),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(idle.send_calls), 1)
            message = idle.send_calls[0][idle.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F8_worker_report"))

    def test_a_new_turn_and_a_report_in_one_tick_send_one_notice(self) -> None:
        # The worker ends a turn and leaves a report in the same tick: F1 already
        # tells the coordinator to read that transcript, so one notice is enough.
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(
                ao_dir / "ao.db",
                [
                    (
                        "rpt_aaaaaaaa-0000-4000-8000-000000000001",
                        "goncloud-orbit-40",
                        "goncloud-orbit",
                        "needs_input",
                        "2026-11-24 17:41:05.000000 +0000 UTC",
                        "pending",
                    )
                ],
            )
            world = self._world(
                ao_dir,
                worker_last_at=_utc(2026, 11, 24, 17, 41, 0),
            )
            report = run_tick(
                state_dir=Path(td) / "state",
                machine="Gon-PC",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 43, 30),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F1_worker_idle"), message)
            self.assertIn(f"ao session get {self.WORKER} --transcript 20", message)

    def test_a_report_written_while_the_coordinator_worked_is_still_sent_after(self) -> None:
        # The coordinator's turn began at 17:44:00Z and the report landed at
        # 17:44:15Z, inside it. Ending the turn must not count as having read it.
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(
                ao_dir / "ao.db",
                [
                    (
                        "rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b",
                        "goncloud-orbit-40",
                        "goncloud-orbit",
                        "needs_input",
                        "2026-11-24 17:44:15.6168078 +0000 UTC",
                        "pending",
                    )
                ],
            )
            state_dir = Path(td) / "state"
            busy = self._world(ao_dir, orch_activity="active")
            busy.transcripts_by_session[self.ORCH] = {
                "transcript": {
                    "turns": [
                        {
                            "id": "turn-busy",
                            "state": "running",
                            "requestedAt": "2026-11-24T17:44:00Z",
                            "startedAt": "2026-11-24T17:44:00Z",
                        }
                    ]
                }
            }
            run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=busy,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 45, 1),
            )
            self.assertEqual(busy.send_calls, [])

            done = self._world(ao_dir, orch_last_at=_utc(2026, 11, 24, 17, 46, 30))
            done.transcripts_by_session[self.ORCH] = {
                "transcript": {
                    "turns": [
                        {
                            "id": "turn-busy",
                            "state": "completed",
                            "requestedAt": "2026-11-24T17:44:00Z",
                            "startedAt": "2026-11-24T17:44:00Z",
                            "completedAt": "2026-11-24T17:46:30Z",
                        }
                    ]
                }
            }
            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=done,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 47, 1),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(done.send_calls), 1)
            message = done.send_calls[0][done.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F8_worker_report"), message)

    def test_a_report_arriving_after_an_already_sent_idle_notice_still_sounds(self) -> None:
        # F1 was delivered at 17:42Z and the worker reported at 17:44:15Z. The idle
        # notice is re-detected every tick and dropped as already sent; that must not
        # swallow the report.
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            db_path = ao_dir / "ao.db"
            _write_reports_db(db_path, [])
            state_dir = Path(td) / "state"
            world = self._world(ao_dir, worker_last_at=_utc(2026, 11, 24, 17, 40, 0))
            run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 42, 1),
            )
            self.assertEqual(len(world.send_calls), 1)
            first = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(first.startswith("[TIMBRE] F1_worker_idle"), first)

            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT INTO reports (id, session_id, project_id, state, note, created_at,"
                " available_at, delivery_state) VALUES (?,?,?,?,?,?,?,?)",
                (
                    "rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b",
                    "goncloud-orbit-40",
                    "goncloud-orbit",
                    "needs_input",
                    "nota de prueba",
                    "2026-11-24 17:44:15.6168078 +0000 UTC",
                    "2026-11-24 17:44:15.6168078 +0000 UTC",
                    "pending",
                ),
            )
            conn.commit()
            conn.close()

            later = self._world(ao_dir, worker_last_at=_utc(2026, 11, 24, 17, 40, 0))
            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 45, 1),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(later.send_calls), 1)
            message = later.send_calls[0][later.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F8_worker_report"), message)

    def test_one_report_and_a_delivered_idle_notice_send_once_over_two_ticks(self) -> None:
        # Tick 1 sends F1 and covers the report. With the coordinator still idle and
        # no new turn, tick 2 must not send the same report again.
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(
                ao_dir / "ao.db",
                [
                    (
                        "rpt_aaaaaaaa-0000-4000-8000-000000000003",
                        "goncloud-orbit-40",
                        "goncloud-orbit",
                        "needs_input",
                        "2026-11-24 17:41:05.000000 +0000 UTC",
                        "pending",
                    )
                ],
            )
            state_dir = Path(td) / "state"
            first = self._world(ao_dir, worker_last_at=_utc(2026, 11, 24, 17, 41, 0))
            run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=first,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 43, 30),
            )
            self.assertEqual(len(first.send_calls), 1)
            message = first.send_calls[0][first.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F1_worker_idle"), message)

            second = self._world(ao_dir, worker_last_at=_utc(2026, 11, 24, 17, 41, 0))
            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=second,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 44, 30),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(second.send_calls, [])

    def test_a_done_report_of_a_terminated_worker_still_sounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(
                ao_dir / "ao.db",
                [
                    (
                        "rpt_done-0000-4000-8000-0000000000002",
                        "goncloud-orbit-40",
                        "goncloud-orbit",
                        "done",
                        "2026-11-24 17:44:15.6168078 +0000 UTC",
                        "pending",
                    )
                ],
            )
            world = FakeAoWorld(
                ao_version="0.15.3",
                projects=[{"id": self.PROJECT, "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id=self.ORCH,
                        project_id=self.PROJECT,
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 17, 17, 18),
                    ),
                    _make_ao_session_json(
                        session_id=self.WORKER,
                        project_id=self.PROJECT,
                        role="worker",
                        activity="exited",
                        status="merged",
                        is_terminated=True,
                        last_activity_at=_utc(2026, 11, 24, 17, 44, 20),
                    ),
                ],
                data_dir=str(ao_dir),
            )
            report = run_tick(
                state_dir=Path(td) / "state",
                machine="Gon-PC",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 17, 45, 1),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F8_worker_report"), message)


class TestQuotaIncidentTransitions(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name)
        self.notifier = FakeNotifier()
        self.world = FakeAoWorld(
            sessions=[
                _make_ao_session_json(
                    session_id="orch-a",
                    project_id="proj-a",
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=self.at(8, 50),
                )
            ]
        )

    def at(self, hour: int, minute: int, second: int = 0) -> datetime:
        return _utc(2026, 11, 24, hour, minute, second)

    def worker(self, session_id: str, *turns: dict[str, Any]) -> None:
        self.world.sessions = [s for s in self.world.sessions if s["id"] != session_id]
        self.world.sessions.append(
            _make_ao_session_json(
                session_id=session_id,
                project_id="proj-a",
                role="worker",
                activity="idle",
                last_activity_at=max(parse_utc_timestamp(t["completedAt"]) for t in turns),
            )
        )
        self.world.turns_by_session[session_id] = list(turns)

    def tick(self, at: datetime) -> TickReport:
        return run_tick(
            state_dir=self.state_dir,
            machine="gon-pc",
            runner=self.world,
            notifier=self.notifier,
            ao_bin="ao",
            now=lambda: at,
        )

    def wait(self) -> QuotaWait:
        return Ledger.load(self.state_dir / "state.json").quota.get("proj-a")

    def test_quota_closes_on_a_completed_turn_hidden_by_a_later_failure(self) -> None:
        quota = _turn("quota", "failed", self.at(9, 0), self.at(9, 2), QUOTA_ERROR_2411)
        self.worker("worker-a", quota)
        self.tick(self.at(9, 3))
        self.assertEqual(self.wait().source_turn_id, "quota")

        self.worker(
            "worker-a",
            quota,
            _turn("healthy", "completed", self.at(9, 9), self.at(9, 10, 10)),
            _turn("other-error", "failed", self.at(9, 10, 20), self.at(9, 10, 40), "provider unavailable"),
        )
        report = self.tick(self.at(9, 15))
        self.assertEqual(
            [a["turn_id"] for a in report.actions if a["event"] == "quota_wait_exit"],
            ["healthy"],
        )
        self.assertTrue(Ledger.load(self.state_dir / "state.json").quota.is_empty())
        self.assertTrue(any("F1_worker_idle" in " ".join(call) for call in self.world.send_calls))
        self.assertEqual(len(self.notifier.messages), 1)

    def test_quota_uses_failure_completion_order_across_workers(self) -> None:
        self.worker(
            "worker-a",
            _turn(
                "failed-first", "failed", self.at(9, 1), self.at(9, 2),
                "Usage limit reached, reset at 2026-11-24 18:58:00",
            ),
        )
        self.tick(self.at(9, 2, 30))
        self.assertEqual(self.wait().next_check, self.at(11, 0))

        self.worker(
            "worker-b",
            _turn(
                "failed-second", "failed", self.at(9, 0), self.at(9, 3),
                "Usage limit reached, reset at 2026-11-24 19:58:00",
            ),
        )
        self.tick(self.at(9, 4))
        self.assertEqual(self.wait().next_check, self.at(12, 0))
        self.tick(self.at(11, 0))
        self.assertEqual(self.world.send_calls, [])
        self.tick(self.at(12, 0))
        self.assertEqual(len(self.world.send_calls), 1)
        self.assertIn("Q_quota_back", " ".join(self.world.send_calls[0]))
        self.assertEqual(len(self.notifier.messages), 1)

    def test_quota_closes_and_reopens_with_no_unblocked_tick(self) -> None:
        self.worker("worker-old", _turn("old-quota", "failed", self.at(9, 0), self.at(9, 2), QUOTA_ERROR_2411))
        self.tick(self.at(9, 3))
        self.assertEqual(self.wait().source_turn_id, "old-quota")

        self.worker("worker-healthy", _turn("healthy", "completed", self.at(9, 9), self.at(9, 10, 10)))
        self.worker(
            "worker-new",
            _turn("new-quota", "failed", self.at(9, 8), self.at(9, 10, 20), "Usage limit reached"),
        )
        report = self.tick(self.at(9, 15))
        self.assertEqual(
            [(a["event"], a["turn_id"]) for a in report.actions
             if a["event"] in {"quota_wait_exit", "quota_wait_enter"}],
            [("quota_wait_exit", "healthy"), ("quota_wait_enter", "new-quota")],
        )
        wait = self.wait()
        self.assertEqual(wait.since, self.at(9, 10, 20))
        self.assertIsNone(wait.resume_at)
        self.assertEqual(wait.seen_turn_ids, ["new-quota"])
        self.assertTrue(
            any(
                a["event"] == "suppressed_quota_wait" and a["kind"] == "F1_worker_idle"
                for a in report.actions
            )
        )
        self.assertEqual(self.world.send_calls, [])
        self.assertEqual(len(self.notifier.messages), 2)



    def test_quota_reads_a_failure_hidden_by_a_newer_non_quota_turn(self) -> None:
        self.worker(
            "worker-a",
            _turn("quota", "failed", self.at(9, 0), self.at(9, 1), QUOTA_ERROR_2411),
            _turn("other", "failed", self.at(9, 2), self.at(9, 3), "provider unavailable"),
        )
        self.tick(self.at(9, 4))
        self.assertEqual(self.wait().next_check, self.at(11, 6, 11))
        self.assertEqual(len(self.notifier.messages), 1)
        self.assertEqual(self.world.send_calls, [])

    def test_an_expired_hour_keeps_the_next_probe_and_cannot_revert_to_an_older_hour(self) -> None:
        self.worker(
            "worker-a",
            _turn("quota", "failed", self.at(9, 0), self.at(9, 1), QUOTA_ERROR_2411),
        )
        self.tick(self.at(9, 2))
        self.tick(self.at(11, 7, 1))
        self.assertEqual(len(self.world.send_calls), 1)

        self.worker(
            "worker-b",
            _turn(
                "expired", "failed", self.at(11, 7, 2), self.at(11, 7, 5),
                "Usage limit reached, reset at 2026-11-24 19:05:04",
            ),
        )
        self.tick(self.at(11, 8))
        self.assertEqual(self.wait().resume_at, self.at(11, 7, 4))
        self.assertEqual(self.wait().next_check, self.at(11, 22, 1))
        self.assertEqual(len(self.world.send_calls), 1)

        self.world.sessions = [s for s in self.world.sessions if s["id"] != "worker-b"]
        self.tick(self.at(11, 22, 1))
        self.assertEqual(self.wait().resume_at, self.at(11, 7, 4))
        self.assertEqual(self.wait().next_check, self.at(11, 37, 1))
        self.assertEqual(len(self.world.send_calls), 2)
        self.assertEqual(len(self.notifier.messages), 1)
        saved = Ledger.load(self.state_dir / "state.json")
        self.assertEqual(
            sorted(key for key in saved.marks.keys() if key.startswith("qback:")),
            ["qback:proj-a:quota:0", "qback:proj-a:quota:1"],
        )

    def test_quota_notifies_at_entry_when_recovery_precedes_coordinator_return(self) -> None:
        orch = self.world.sessions.pop()
        self.worker(
            "worker-a",
            _turn("quota", "failed", self.at(9, 0), self.at(9, 1), "Usage limit reached"),
        )
        self.tick(self.at(9, 2))
        self.assertEqual(len(self.notifier.messages), 1)
        self.assertEqual(self.world.send_calls, [])

        self.worker(
            "worker-b",
            _turn("healthy", "completed", self.at(9, 3), self.at(9, 4)),
        )
        report = self.tick(self.at(9, 5))
        self.assertTrue(any(a["event"] == "quota_wait_exit" for a in report.actions))
        self.assertTrue(Ledger.load(self.state_dir / "state.json").quota.is_empty())

        self.world.sessions.append(orch)
        self.tick(self.at(9, 18))
        self.assertEqual(len(self.notifier.messages), 1)
        self.assertFalse(any("Q_quota_back" in " ".join(call) for call in self.world.send_calls))

    def test_first_readable_hour_already_expired_triggers_the_first_probe(self) -> None:
        failed_at = self.at(11, 3)
        _seed_state(
            self.state_dir,
            quota_wait={
                "proj-a": QuotaWait(
                    since=failed_at,
                    source_session_id="worker-a",
                    source_turn_id="quota",
                    resume_at=None,
                    next_check=self.at(11, 18),
                )
            },
        )
        self.worker(
            "worker-a",
            _turn("quota", "failed", self.at(11, 2), failed_at, QUOTA_ERROR_2411),
        )

        self.tick(self.at(11, 7, 1))
        self.assertEqual(len(self.world.send_calls), 1)
        self.assertIn("Q_quota_back", " ".join(self.world.send_calls[0]))
        wait = self.wait()
        self.assertEqual(wait.resume_at, self.at(11, 6, 11))
        self.assertEqual(wait.probe_seq, 1)
        self.assertEqual(wait.next_check, self.at(11, 22, 1))
        self.assertEqual(self.notifier.messages, [])


if __name__ == "__main__":
    unittest.main()
