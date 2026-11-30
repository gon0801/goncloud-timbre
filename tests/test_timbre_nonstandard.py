"""A coordinator in an unknown or waiting activity hears from David once."""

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


class TestDispatchFlows(unittest.TestCase):
    def test_is_cid_not_found_does_not_treat_session_not_found_as_missing_cid(self) -> None:
        from timbre.delivery import _is_cid_not_found

        self.assertFalse(_is_cid_not_found(CmdResult(1, "", "Error: session orch-a not found")))
        self.assertFalse(_is_cid_not_found(CmdResult(1, "", "Error: project proj-a not found")))
        self.assertTrue(
            _is_cid_not_found(CmdResult(1, "", "client-message-id abc123 not found in daemon"))
        )
        self.assertTrue(_is_cid_not_found(CmdResult(1, "", "unknown client-message-id: abc123")))

    def test_tick_dry_run_does_not_create_repo_cache_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fresh_dir = Path(td) / "fresh-state"
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": "git@github.com:gon0801/repo-a.git"}],
                prs_by_repo={"gon0801/repo-a": []},
            )
            buf = io.StringIO()
            rc = main(
                ["tick", "--dry-run", "--state-dir", str(fresh_dir), "--machine", "mac-test"],
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                stdout=buf,
            )
            self.assertEqual(rc, EXIT_OK)
            self.assertFalse((fresh_dir / "repo_cache.json").exists())
            self.assertFalse(fresh_dir.exists())


    def _nonstandard_world(self, activity: str) -> FakeAoWorld:
        t0 = _utc(2026, 11, 23, 20, 30, 0)
        return FakeAoWorld(
            projects=[{"id": "proj-a", "repo": None}],
            sessions=[
                _make_ao_session_json(
                    session_id="orch-a",
                    project_id="proj-a",
                    role="orchestrator",
                    activity=activity,
                    last_activity_at=t0 - timedelta(minutes=5),
                ),
                _make_ao_session_json(
                    session_id="w-a",
                    project_id="proj-a",
                    role="worker",
                    activity="idle",
                    last_activity_at=t0 - timedelta(minutes=3),
                ),
            ],
        )

    def test_waiting_input_orchestrator_is_not_woken_and_alerts_david_once(self) -> None:
        t0 = _utc(2026, 11, 23, 20, 30, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._nonstandard_world("waiting_input")
            notifier = FakeNotifier()

            def tick(at: datetime):
                return run_tick(
                    state_dir=state_dir,
                    machine="Gon-PC",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                    gh_bin="gh",
                    now=lambda: at,
                )

            r1 = tick(t0)
            self.assertEqual(r1.status, "ok")
            self.assertEqual(world.send_calls, [])
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("esperando a una persona", notifier.messages[0])
            self.assertIn("orch-a", notifier.messages[0])
            self.assertIn("proj-a", notifier.messages[0])
            events = [a["event"] for a in r1.actions]
            self.assertIn("nonstandard_session_activity", events)
            self.assertIn("deferred_nonstandard_activity", events)

            tick(t0 + timedelta(seconds=60))
            self.assertEqual(world.send_calls, [])
            self.assertEqual(len(notifier.messages), 1)

    def test_unknown_activity_alerts_david_once_and_does_not_wake(self) -> None:
        t0 = _utc(2026, 11, 23, 20, 30, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._nonstandard_world("paused")
            notifier = FakeNotifier()

            def tick(at: datetime):
                return run_tick(
                    state_dir=state_dir,
                    machine="Gon-PC",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                    gh_bin="gh",
                    now=lambda: at,
                )

            tick(t0)
            self.assertEqual(world.send_calls, [])
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("no conoce (paused)", notifier.messages[0])

            tick(t0 + timedelta(seconds=60))
            self.assertEqual(len(notifier.messages), 1)

    def test_contract_alert_names_machine_project_and_session_in_plain_spanish(self) -> None:
        t0 = _utc(2026, 11, 23, 20, 30, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0 - timedelta(minutes=5),
                    ),
                    _make_ao_session_json(
                        session_id="w-a",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=t0 - timedelta(minutes=3),
                    ),
                ],
                turns_by_session={"w-a": [{"state": "completed"}]},
            )
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0,
            )
            # Rewritten in PR2 (B1, B2): the broken turn leaves proj-a unread and the tick
            # ends `ok`; the alert still names machine, project and session, and says
            # that Timbre went on with the other projects instead of "this cycle stopped".
            self.assertEqual(report.status, "ok")
            self.assertEqual(
                notifier.messages,
                [
                    "Timbre en Gon-PC.\n"
                    "Contrato roto con Agent Orchestrator 0.14.0: devolvió una respuesta que "
                    "Timbre no entiende.\n"
                    "Proyecto: proj-a. Sesión: w-a.\n"
                    "Timbre dejó ese proyecto sin revisar y siguió con los demás proyectos. "
                    "No hace falta que hagas nada si pasa una sola vez; si se repite, revisa la "
                    "versión de Agent Orchestrator en Gon-PC."
                ],
            )
            saved = Ledger.load(state_dir / "state.json")
            self.assertEqual(
                saved.marks.status(
                    "cli_drift:Gon-PC:0.14.0:ao session get <session> --transcript 60 --cap 400 --json"
                ),
                "sent",
            )
            self.assertEqual(saved.unreadable_at("proj-a"), "2026-11-23T20:30:00Z")


    def test_ci_done_waits_for_a_waiting_orchestrator_and_sounds_on_resume(self) -> None:
        t0 = _utc(2026, 11, 23, 20, 30, 0)
        head = "abcdef1234567890"
        repo = "gon0801/repo-a"

        def tick(world: FakeAoWorld, state_dir: Path, at: datetime):
            return run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: at,
            )

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": f"git@github.com:{repo}.git"}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="waiting_input",
                        last_activity_at=t0 - timedelta(minutes=5),
                    ),
                    _make_ao_session_json(
                        session_id="w-a",
                        project_id="proj-a",
                        role="worker",
                        activity="active",
                        last_activity_at=t0,
                        pr_numbers=[10],
                    ),
                ],
                prs_by_repo={
                    repo: [_pr_payload(10, head, status="IN_PROGRESS", conclusion="", updated_at=t0)]
                },
            )
            tick(world, state_dir, t0)

            world.sessions[1] = _make_ao_session_json(
                session_id="w-a",
                project_id="proj-a",
                role="worker",
                activity="idle",
                last_activity_at=t0,
                pr_numbers=[10],
            )
            world.prs_by_repo[repo] = [
                _pr_payload(
                    10,
                    head,
                    status="COMPLETED",
                    conclusion="SUCCESS",
                    updated_at=t0 + timedelta(seconds=150),
                )
            ]
            r2 = tick(world, state_dir, t0 + timedelta(seconds=150))
            self.assertEqual(world.send_calls, [])
            self.assertIn(
                "deferred_nonstandard_activity",
                [a["event"] for a in r2.actions],
            )

            # The person answers: the orchestrator is idle again, the head is current
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-a",
                project_id="proj-a",
                role="orchestrator",
                activity="idle",
                last_activity_at=t0 + timedelta(seconds=180),
            )
            r3 = tick(world, state_dir, t0 + timedelta(seconds=210))
            self.assertEqual(len(world.send_calls), 1)
            self.assertIn("PR #10", " ".join(world.send_calls[0]))
            self.assertIn(("F2_ci_done", "sent"), [(a["kind"], a["event"]) for a in r3.actions])

    def test_successful_retry_of_a_waiting_alert_is_not_sent_again(self) -> None:
        t0 = _utc(2026, 11, 23, 20, 30, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._nonstandard_world("waiting_input")
            notifier = FakeNotifier(ok=False)

            def tick(at: datetime):
                return run_tick(
                    state_dir=state_dir,
                    machine="Gon-PC",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                    gh_bin="gh",
                    now=lambda: at,
                )

            tick(t0)
            self.assertEqual(len(notifier.messages), 1)
            notifier.ok = True
            tick(t0 + timedelta(seconds=60))
            self.assertEqual(len(notifier.messages), 2)
            tick(t0 + timedelta(seconds=120))
            self.assertEqual(len(notifier.messages), 2)

    def test_silencing_after_a_failed_alert_stops_the_retry(self) -> None:
        t0 = _utc(2026, 11, 23, 20, 30, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._nonstandard_world("waiting_input")
            notifier = FakeNotifier(ok=False)

            def tick(at: datetime):
                return run_tick(
                    state_dir=state_dir,
                    machine="Gon-PC",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                    gh_bin="gh",
                    now=lambda: at,
                )

            tick(t0)
            self.assertEqual(len(notifier.messages), 1)

            SilenceStore(
                entries={"proj-a": {"reason": "test", "since": "2026-11-23T20:35:00Z"}}
            ).save(state_dir / "silence.json")
            notifier.ok = True
            tick(t0 + timedelta(seconds=60))
            self.assertEqual(len(notifier.messages), 1)
            tick(t0 + timedelta(seconds=120))
            self.assertEqual(len(notifier.messages), 1)

    def test_silenced_project_gets_no_activity_alert(self) -> None:
        t0 = _utc(2026, 11, 23, 20, 30, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            SilenceStore(
                entries={"proj-a": {"reason": "test", "since": "2026-11-23T20:00:00Z"}}
            ).save(state_dir / "silence.json")
            world = self._nonstandard_world("waiting_input")
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(notifier.messages, [])
            self.assertEqual(world.send_calls, [])


if __name__ == "__main__":
    unittest.main()
