"""The worker nobody announced wakes its coordinator once."""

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


class TestTheWorkerNobodyAnnouncedDispatch(unittest.TestCase):
    t0 = _utc(2026, 11, 26, 20, 0, 0)

    def _sessions(self, *, orch_activity: str, workers: tuple[str, ...]) -> list[dict[str, Any]]:
        return [
            _make_ao_session_json(
                session_id="orch-a",
                project_id="proj-a",
                role="orchestrator",
                activity=orch_activity,
                last_activity_at=self.t0,
            ),
            *(
                _make_ao_session_json(
                    session_id=worker,
                    project_id="proj-a",
                    role="worker",
                    activity="active",
                    last_activity_at=self.t0,
                )
                for worker in workers
            ),
        ]

    def _tick(self, state_dir: Path, world: FakeAoWorld, minutes: int) -> TickReport:
        return run_tick(
            state_dir=state_dir,
            machine="mac-test",
            runner=world,
            notifier=FakeNotifier(),
            ao_bin="ao",
            now=lambda: self.t0 + timedelta(minutes=minutes),
        )

    def test_new_worker_is_announced_once_and_never_at_startup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(sessions=self._sessions(orch_activity="idle", workers=("w-1",)))

            self._tick(state_dir, world, 1)
            self.assertEqual(world.send_calls, [])

            world.sessions = self._sessions(orch_activity="idle", workers=("w-1", "w-2"))
            r2 = self._tick(state_dir, world, 2)
            self.assertEqual([a["event"] for a in r2.actions], ["sent"])
            self.assertEqual(r2.actions[0]["kind"], "F9_worker_new")
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(
                message.startswith(
                    "[TIMBRE] F9_worker_new (proj-a): Trabajador nuevo; lee su encargo: "
                    "ao session get w-2 --transcript 40."
                ),
                message,
            )
            self.assertEqual(message.count("w-2"), 1)

            r3 = self._tick(state_dir, world, 3)
            self.assertEqual(r3.actions, ())
            self.assertEqual(len(world.send_calls), 1)

    def test_a_busy_coordinator_hears_about_the_new_worker_when_it_is_free(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(sessions=self._sessions(orch_activity="active", workers=()))
            self._tick(state_dir, world, 1)

            world.sessions = self._sessions(orch_activity="active", workers=("w-2",))
            r2 = self._tick(state_dir, world, 2)
            self.assertEqual([a["event"] for a in r2.actions], ["deferred_active"])
            self.assertEqual(world.send_calls, [])

            world.sessions = self._sessions(orch_activity="idle", workers=("w-2",))
            r3 = self._tick(state_dir, world, 3)
            self.assertEqual([a["event"] for a in r3.actions], ["sent"])
            self.assertEqual(r3.actions[0]["kind"], "F9_worker_new")

            r4 = self._tick(state_dir, world, 4)
            self.assertEqual(r4.actions, ())
            self.assertEqual(len(world.send_calls), 1)

    def test_a_tick_limited_to_another_project_does_not_swallow_the_new_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(sessions=self._sessions(orch_activity="idle", workers=("w-1",)))
            self._tick(state_dir, world, 1)

            world.sessions = self._sessions(orch_activity="idle", workers=("w-1", "w-2"))
            run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: self.t0 + timedelta(minutes=2),
                config=TickConfig(only_projects=frozenset({"proj-b"})),
            )
            self.assertEqual(world.send_calls, [])

            r3 = self._tick(state_dir, world, 3)
            self.assertEqual([a["event"] for a in r3.actions], ["sent"])
            self.assertEqual(r3.actions[0]["kind"], "F9_worker_new")

    def _session(
        self,
        session_id: str,
        *,
        role: str = "worker",
        activity: str = "active",
        is_terminated: bool = False,
        seconds: int = 0,
        project_id: str = "proj-a",
    ) -> dict[str, Any]:
        return _make_ao_session_json(
            session_id=session_id,
            project_id=project_id,
            role=role,
            activity=activity,
            is_terminated=is_terminated,
            last_activity_at=self.t0 + timedelta(seconds=seconds),
        )

    @staticmethod
    def _sent(report: TickReport) -> list[str]:
        return [a["kind"] for a in report.actions if a["event"] == "sent"]

    def test_announcing_an_idle_worker_does_not_swallow_its_idle_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            idle_worker = self._session("w-2", activity="idle", seconds=100)
            world = FakeAoWorld(sessions=[self._session("orch-a", role="orchestrator", activity="idle")])
            self._tick(state_dir, world, 1)

            world.sessions = [
                self._session("orch-a", role="orchestrator", activity="idle"),
                idle_worker,
            ]
            self.assertEqual(self._sent(self._tick(state_dir, world, 2)), ["F9_worker_new"])

            world.sessions = [
                self._session("orch-a", role="orchestrator", activity="idle", seconds=150),
                idle_worker,
            ]
            self.assertEqual(self._sent(self._tick(state_dir, world, 3)), [])

            r4 = self._tick(state_dir, world, 4)
            self.assertEqual(self._sent(r4), ["F1_worker_idle"])
            self.assertEqual(len(world.send_calls), 2)

            self.assertEqual(self._sent(self._tick(state_dir, world, 5)), [])

    def test_a_replacement_coordinator_hears_about_the_worker_its_busy_predecessor_missed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(sessions=[self._session("orch-a", role="orchestrator")])
            self._tick(state_dir, world, 1)

            world.sessions = [self._session("orch-a", role="orchestrator"), self._session("w-2")]
            r2 = self._tick(state_dir, world, 2)
            self.assertEqual([a["event"] for a in r2.actions], ["deferred_active"])

            world.sessions = [
                self._session("orch-a", role="orchestrator", is_terminated=True),
                self._session("w-2"),
            ]
            self._tick(state_dir, world, 3)
            self.assertEqual(world.send_calls, [])

            world.sessions = [
                self._session("orch-a", role="orchestrator", is_terminated=True),
                self._session("orch-b", role="orchestrator", activity="idle", seconds=200),
                self._session("w-2"),
            ]
            r4 = self._tick(state_dir, world, 4)
            self.assertEqual(self._sent(r4), ["F9_worker_new"])
            self.assertEqual(world.send_calls[0][world.send_calls[0].index("--session") + 1], "orch-b")

            self.assertEqual(self._sent(self._tick(state_dir, world, 5)), [])

    def test_a_worker_born_without_a_coordinator_is_announced_when_one_arrives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(sessions=[self._session("w-1")])
            self._tick(state_dir, world, 1)

            world.sessions = [self._session("w-1"), self._session("w-2"), self._session("w-3")]
            self._tick(state_dir, world, 2)
            self.assertEqual(world.send_calls, [])

            world.sessions = [
                self._session("w-1"),
                self._session("w-2"),
                self._session("w-3", is_terminated=True),
                self._session("orch-a", role="orchestrator", activity="idle"),
            ]
            r3 = self._tick(state_dir, world, 3)
            self.assertEqual(self._sent(r3), ["F9_worker_new"])
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertIn("ao session get w-2 --transcript 40", message)

            self.assertEqual(self._sent(self._tick(state_dir, world, 4)), [])
            self.assertEqual(len(world.send_calls), 1)

    def test_long_ids_keep_the_whole_new_worker_action(self) -> None:
        project_id = "goncloud-orbit-temporada-invierno-2026xx"
        session_id = "w-" + "a1b2c3d4" * 7 + "e5f6g7"
        self.assertEqual((len(project_id), len(session_id)), (40, 64))
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            orch = self._session(
                "orch-a", role="orchestrator", activity="idle", project_id=project_id
            )
            world = FakeAoWorld(projects=[{"id": project_id, "repo": None}], sessions=[orch])
            self._tick(state_dir, world, 1)

            world.sessions = [orch, self._session(session_id, project_id=project_id)]
            r2 = self._tick(state_dir, world, 2)
            self.assertEqual(self._sent(r2), ["F9_worker_new"])
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertLessEqual(len(message), 400)
            self.assertIn(f"ao session get {session_id} --transcript 40", message)
            self.assertIn("Compuerta de plan", message)
            self.assertTrue(message.endswith("antes de que siga programando."), message)

    def _announce_idle_worker(self, state_dir: Path, world: FakeAoWorld) -> dict[str, Any]:
        idle_worker = self._session("w-2", activity="idle", seconds=100)
        world.sessions = [self._session("orch-a", role="orchestrator", activity="idle")]
        self._tick(state_dir, world, 1)
        world.sessions = [
            self._session("orch-a", role="orchestrator", activity="idle"),
            idle_worker,
        ]
        self.assertEqual(self._sent(self._tick(state_dir, world, 2)), ["F9_worker_new"])
        return idle_worker

    def test_a_later_coordinator_turn_ends_the_idle_baseline_of_the_wake(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld()
            idle_worker = self._announce_idle_worker(state_dir, world)

            world.sessions = [
                self._session("orch-a", role="orchestrator", activity="idle", seconds=150),
                idle_worker,
            ]
            self.assertEqual(self._sent(self._tick(state_dir, world, 3)), [])

            world.sessions = [
                self._session("orch-a", role="orchestrator", activity="idle", seconds=200),
                idle_worker,
            ]
            self.assertEqual(self._sent(self._tick(state_dir, world, 4)), [])
            self.assertEqual(self._sent(self._tick(state_dir, world, 5)), [])
            self.assertEqual(len(world.send_calls), 1)

    def test_an_ended_idle_baseline_stays_ended_when_turns_go_unread(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld()
            idle_worker = self._announce_idle_worker(state_dir, world)

            for minute, seconds in ((3, 150), (4, 200)):
                world.sessions = [
                    self._session("orch-a", role="orchestrator", activity="idle", seconds=seconds),
                    idle_worker,
                ]
                self.assertEqual(self._sent(self._tick(state_dir, world, minute)), [])

            world.transcripts_by_session["orch-a"] = {"transcript": {}}
            self.assertEqual(self._sent(self._tick(state_dir, world, 5)), [])
            self.assertEqual(len(world.send_calls), 1)

    def test_a_wake_and_a_later_turn_seen_in_one_tick_end_the_idle_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld()
            idle_worker = self._announce_idle_worker(state_dir, world)

            world.sessions = [
                self._session("orch-a", role="orchestrator", activity="idle", seconds=200),
                idle_worker,
            ]
            world.turns_by_session["orch-a"] = [
                _turn(
                    "turn-wake",
                    "completed",
                    self.t0 + timedelta(seconds=130),
                    self.t0 + timedelta(seconds=150),
                ),
                _turn(
                    "turn-later",
                    "completed",
                    self.t0 + timedelta(seconds=180),
                    self.t0 + timedelta(seconds=200),
                ),
            ]
            self.assertEqual(self._sent(self._tick(state_dir, world, 4)), [])
            self.assertEqual(self._sent(self._tick(state_dir, world, 5)), [])
            self.assertEqual(len(world.send_calls), 1)

    def test_a_replacement_coordinator_does_not_inherit_the_idle_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld()
            idle_worker = self._announce_idle_worker(state_dir, world)

            world.sessions = [
                self._session("orch-a", role="orchestrator", is_terminated=True),
                self._session("orch-b", role="orchestrator", activity="idle", seconds=150),
                idle_worker,
            ]
            self.assertEqual(self._sent(self._tick(state_dir, world, 3)), [])
            self.assertEqual(self._sent(self._tick(state_dir, world, 4)), [])
            self.assertEqual(self._sent(self._tick(state_dir, world, 5)), [])
            self.assertEqual(len(world.send_calls), 1)


if __name__ == "__main__":
    unittest.main()
