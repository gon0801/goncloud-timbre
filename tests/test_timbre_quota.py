"""A quota incident holds its wait and sends one probe on the coordinator itinerary."""

from __future__ import annotations

from __future__ import annotations

from dataclasses import FrozenInstanceError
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
from timbre.guard import (
    ActionGuard,
    CmdResult,
    LockViolationError,
    NotifyResult,
    build_ssh_telegram_argv as _build_ssh_telegram_argv,
)
from timbre.models import Hecho, SessionSnapshot, format_utc_timestamp, parse_utc_timestamp
from timbre.ledger import Ledger, QueuedAlert, WakeCheck
from timbre.tick import TickConfig, TickReport, run_tick
from timbre.quota import ProviderStopKind, QuotaWait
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


class TestQuotaWakeAndReplay(unittest.TestCase):
    def test_failed_turn_by_other_cause_is_not_a_wake(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 23, 10, 0, 0)
            t_worker = _utc(2026, 11, 23, 10, 2, 0)
            world = FakeAoWorld(
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t_orch,
                    ),
                    _make_ao_session_json(
                        session_id="w-1",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_worker,
                    ),
                ]
            )
            notifier = FakeNotifier()
            r1 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 5, 0),
            )
            self.assertEqual(len(world.send_calls), 1)
            self.assertEqual(r1.actions[0]["event"], "sent")

            failed_at = _utc(2026, 11, 23, 10, 5, 30)
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-a",
                project_id="proj-a",
                role="orchestrator",
                activity="idle",
                last_activity_at=failed_at,
            )
            world.turns_by_session["orch-a"] = [
                _turn(
                    "turn-failed",
                    "failed",
                    _utc(2026, 11, 23, 10, 5, 5),
                    failed_at,
                    "provider stopped responding: no ACP output for 15m0s",
                )
            ]
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 6, 0),
            )
            self.assertFalse(any(a["event"] == "wake_confirmed" for a in r2.actions))
            self.assertTrue(any(a["event"] == "wake_failed" for a in r2.actions))
            saved = Ledger.load(state_dir / "state.json")
            self.assertEqual(saved.attention.streak("proj-a"), 1)
            self.assertFalse(saved.attention.waiting("proj-a"))
            self.assertTrue(saved.quota.is_empty())

    def test_quota_wait_holds_project_then_one_quota_back_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_failed = _utc(2026, 11, 23, 10, 18, 17)
            world = FakeAoWorld(
                projects=[{"id": "goncloud-orbit", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="goncloud-orbit",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 23, 10, 15, 11),
                    ),
                    _make_ao_session_json(
                        session_id="w-1",
                        project_id="goncloud-orbit",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_failed,
                    ),
                ],
                turns_by_session={
                    "w-1": [
                        _turn(
                            "turn-quota",
                            "failed",
                            _utc(2026, 11, 23, 10, 14, 29),
                            t_failed,
                            QUOTA_ERROR_2311,
                        )
                    ]
                },
            )
            notifier = FakeNotifier()
            enter = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 19, 1),
            )
            self.assertEqual(world.send_calls, [])
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("Se acabó la cuota", notifier.messages[0])
            self.assertIn("05:28", notifier.messages[0])
            saved = Ledger.load(state_dir / "state.json")
            wait = saved.quota.get("goncloud-orbit")
            self.assertEqual(
                wait.resume_at, _utc(2026, 11, 23, 12, 28, 24)
            )
            self.assertTrue(any(a["event"] == "quota_wait_enter" for a in enter.actions))

            # The whole hold: no orchestrator nudge, no F5, no new Telegram.
            for minute in range(20, 149):
                now = _utc(2026, 11, 23, 10, 0, 0) + timedelta(minutes=minute)
                if now > _utc(2026, 11, 23, 12, 28, 0):
                    break
                run_tick(
                    state_dir=state_dir,
                    machine="gon-pc",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                    now=lambda now=now: now,
                )
            self.assertEqual(world.send_calls, [])
            self.assertEqual(len(notifier.messages), 1)

            # 12:29:01: the first tick after the reset plus grace.
            qback = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 12, 29, 1),
            )
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][-1]
            self.assertTrue(message.startswith("[TIMBRE] Q_quota_back (goncloud-orbit):"))
            self.assertIn("volvió la cuota", message)
            self.assertIn("turno fallido", message)
            self.assertIn("reanúdalos con ao send", message)
            self.assertEqual(len(notifier.messages), 1)
            saved_after = Ledger.load(state_dir / "state.json")
            # Delivery is not recovery: the incident stays open until a healthy turn.
            self.assertIsNotNone(saved_after.quota.get("goncloud-orbit"))
            self.assertEqual(saved_after.quota.get("goncloud-orbit").probe_seq, 1)
            self.assertEqual(
                saved_after.quota.get("goncloud-orbit").next_check,
                _utc(2026, 11, 23, 12, 44, 1),
            )
            self.assertFalse(
                any(a["event"] == "quota_wait_exit" for a in qback.actions)
            )

            # The coordinator answers with a healthy turn -> wake confirmed.
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-a",
                project_id="goncloud-orbit",
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 23, 12, 29, 10),
            )
            world.turns_by_session["orch-a"] = [
                _turn(
                    "turn-back",
                    "completed",
                    _utc(2026, 11, 23, 12, 29, 2),
                    _utc(2026, 11, 23, 12, 29, 10),
                )
            ]
            woke = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 12, 30, 1),
            )
            wake_events = [a for a in woke.actions if a["event"] == "wake_confirmed"]
            self.assertEqual(len(wake_events), 1)
            self.assertEqual(wake_events[0]["wake_latency_s"], 9)
            closed = Ledger.load(state_dir / "state.json")
            self.assertTrue(closed.quota.is_empty())
            self.assertEqual(
                sorted(closed.quota.answered_for("goncloud-orbit")), ["turn-quota"]
            )
            self.assertEqual(len(notifier.messages), 1)

    def test_shared_quota_incident_ignores_every_failed_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_worker = _utc(2026, 11, 23, 10, 18, 17)
            failed_orch = _utc(2026, 11, 23, 10, 21, 6)
            world = FakeAoWorld(
                projects=[{"id": "proj-shared", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-s",
                        project_id="proj-shared",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=failed_orch,
                    ),
                    _make_ao_session_json(
                        session_id="w-s",
                        project_id="proj-shared",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_worker,
                    ),
                ],
                turns_by_session={
                    "orch-s": [
                        _turn(
                            "turn-orch-quota",
                            "failed",
                            _utc(2026, 11, 23, 10, 21, 5),
                            failed_orch,
                            QUOTA_ERROR_2311,
                        )
                    ],
                    "w-s": [
                        _turn(
                            "turn-worker-quota",
                            "failed",
                            _utc(2026, 11, 23, 10, 14, 29),
                            failed_worker,
                            QUOTA_ERROR_2311,
                        )
                    ],
                },
            )
            notifier = FakeNotifier()
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 22, 1),
            )
            self.assertEqual(len(notifier.messages), 1)
            saved = Ledger.load(state_dir / "state.json")
            self.assertEqual(
                sorted(saved.quota.get("proj-shared").seen_turn_ids),
                ["turn-orch-quota", "turn-worker-quota"],
            )

            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 12, 29, 1),
            )
            self.assertEqual(len(world.send_calls), 1)
            self.assertEqual(len(notifier.messages), 1)
            after = Ledger.load(state_dir / "state.json")
            self.assertIsNotNone(after.quota.get("proj-shared"))
            self.assertEqual(after.quota.get("proj-shared").probe_seq, 1)
            self.assertFalse(after.quota.answered_for("proj-shared"))

            # Both failures are answered: the next tick must not open a second wait.
            healthy_at = _utc(2026, 11, 23, 12, 29, 10)
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-s",
                project_id="proj-shared",
                role="orchestrator",
                activity="idle",
                last_activity_at=healthy_at,
            )
            world.turns_by_session["orch-s"] = [
                _turn(
                    "turn-orch-back",
                    "completed",
                    _utc(2026, 11, 23, 12, 29, 2),
                    healthy_at,
                )
            ]
            final_tick = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 12, 30, 1),
            )
            self.assertEqual(len(world.send_calls), 1)
            self.assertEqual(len(notifier.messages), 1)
            self.assertTrue(Ledger.load(state_dir / "state.json").quota.is_empty())
            self.assertEqual(
                sorted(Ledger.load(state_dir / "state.json").quota.answered_for("proj-shared")),
                ["turn-orch-quota", "turn-worker-quota"],
            )
            self.assertTrue(
                any(a["event"] == "wake_confirmed" for a in final_tick.actions)
            )

    def test_pending_f5_is_dropped_when_quota_appears_in_the_same_tick(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 23, 10, 18, 17)
            now = _utc(2026, 11, 23, 10, 19, 1)
            _seed_state(
                state_dir,
                pending_david_alerts=[
                    {
                        "fact_key": "f5:proj-q:old",
                        "text": "F5 pendiente",
                        "queued_at": format_utc_timestamp(now),
                        "kind": "F5_stalled_2h",
                        "project_id": "proj-q",
                    },
                    {
                        "fact_key": "f4:proj-q:old",
                        "text": "F4 pendiente",
                        "queued_at": format_utc_timestamp(now),
                        "kind": "F4_orch_terminated",
                        "project_id": "proj-q",
                    },
                ],
            )
            world = FakeAoWorld(
                projects=[{"id": "proj-q", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-q",
                        project_id="proj-q",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 23, 10, 15, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-q",
                        project_id="proj-q",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    ),
                ],
                turns_by_session={
                    "w-q": [
                        _turn(
                            "turn-new",
                            "failed",
                            _utc(2026, 11, 23, 10, 14, 0),
                            failed_at,
                            QUOTA_ERROR_2311,
                        )
                    ]
                },
            )
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: now,
            )
            self.assertEqual(len(notifier.messages), 2)
            self.assertEqual(notifier.messages[0], "F4 pendiente")
            self.assertIn("Se acabó la cuota", notifier.messages[1])
            self.assertNotIn("F5 pendiente", notifier.messages)
            self.assertTrue(
                any(a["event"] == "david_alert_dropped_quota_wait" for a in report.actions)
            )
            saved = Ledger.load(state_dir / "state.json")
            self.assertEqual(len(saved.alerts), 0)
            self.assertEqual(saved.quota.get("proj-q").seen_turn_ids, ("turn-new",))

    def test_only_project_filter_does_not_touch_other_projects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 23, 10, 18, 17)
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": None}, {"id": "proj-b", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 23, 10, 15, 0),
                    ),
                    _make_ao_session_json(
                        session_id="orch-b",
                        project_id="proj-b",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 23, 10, 15, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-b",
                        project_id="proj-b",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    ),
                ],
                turns_by_session={
                    "w-b": [
                        _turn(
                            "turn-b",
                            "failed",
                            _utc(2026, 11, 23, 10, 14, 0),
                            failed_at,
                            QUOTA_ERROR_2311,
                        )
                    ]
                },
            )
            notifier = FakeNotifier()
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                config=TickConfig(only_projects=frozenset({"proj-a"})),
                now=lambda: _utc(2026, 11, 23, 10, 19, 1),
            )
            self.assertEqual(notifier.messages, [])
            self.assertTrue(Ledger.load(state_dir / "state.json").quota.is_empty())

    def test_only_project_filter_leaves_other_waits_unfinalized(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            now = _utc(2026, 11, 23, 10, 19, 1)
            _seed_state(
                state_dir,
                sent_keys={
                    "qback:proj-b:turn-b": {
                        "status": "sent",
                        "updated_at": format_utc_timestamp(now),
                    }
                },
                quota_wait={
                    "proj-b": QuotaWait(
                        since=now,
                        source_session_id="w-b",
                        source_turn_id="turn-b",
                        resume_at=None,
                        next_check=_utc(2026, 11, 23, 10, 34, 0),
                        seen_turn_ids=("turn-b",),
                    )
                },
            )
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=now,
                    )
                ],
            )
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                config=TickConfig(only_projects=frozenset({"proj-a"})),
                now=lambda: now,
            )
            saved = Ledger.load(state_dir / "state.json")
            self.assertIsNotNone(saved.quota.get("proj-b"))
            self.assertFalse(saved.quota.to_answered())

    def test_quota_without_reset_time_probes_every_15_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_failed = _utc(2026, 11, 23, 10, 18, 17)
            world = FakeAoWorld(
                projects=[{"id": "proj-q", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-q",
                        project_id="proj-q",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 23, 10, 15, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-q",
                        project_id="proj-q",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_failed,
                    ),
                ],
                turns_by_session={
                    "w-q": [
                        _turn(
                            "turn-nohora",
                            "failed",
                            _utc(2026, 11, 23, 10, 14, 0),
                            t_failed,
                            "Usage limit reached for 5 hour.",
                        )
                    ]
                },
            )
            notifier = FakeNotifier()
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 19, 1),
            )
            saved = Ledger.load(state_dir / "state.json")
            self.assertEqual(
                saved.quota.get("proj-q").next_check, t_failed + timedelta(minutes=15)
            )
            self.assertEqual(world.send_calls, [])

            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 25, 1),
            )
            self.assertEqual(world.send_calls, [])

            probe = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 34, 1),
            )
            self.assertEqual(len(world.send_calls), 1)
            self.assertIn("Q_quota_back", world.send_calls[0][-1])
            self.assertEqual(len(notifier.messages), 1)
            self.assertFalse(
                any(a["event"] == "quota_wait_exit" for a in probe.actions)
            )
            saved_probe = Ledger.load(state_dir / "state.json")
            self.assertEqual(saved_probe.quota.get("proj-q").probe_seq, 1)
            self.assertEqual(
                saved_probe.quota.get("proj-q").next_check,
                _utc(2026, 11, 23, 10, 49, 1),
            )

            # The next probes touch the coordinator every 15 minutes, never David.
            for label, moment in (
                ("10:49", _utc(2026, 11, 23, 10, 49, 1)),
                ("11:04", _utc(2026, 11, 23, 11, 4, 1)),
            ):
                with self.subTest(probe=label):
                    run_tick(
                        state_dir=state_dir,
                        machine="gon-pc",
                        runner=world,
                        notifier=notifier,
                        ao_bin="ao",
                        now=lambda moment=moment: moment,
                    )
            self.assertEqual(len(world.send_calls), 3)
            self.assertEqual(len(notifier.messages), 1)

            # The first healthy turn closes the incident.
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-q",
                project_id="proj-q",
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 23, 11, 4, 9),
            )
            world.turns_by_session["orch-q"] = [
                _turn(
                    "turn-healthy",
                    "completed",
                    _utc(2026, 11, 23, 11, 4, 2),
                    _utc(2026, 11, 23, 11, 4, 9),
                )
            ]
            closed = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 11, 5, 1),
            )
            self.assertTrue(any(a["event"] == "quota_wait_exit" for a in closed.actions))
            self.assertTrue(Ledger.load(state_dir / "state.json").quota.is_empty())
            self.assertEqual(len(notifier.messages), 1)

    def test_second_quota_failure_reads_the_new_reset_time(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_failed = _utc(2026, 11, 23, 10, 18, 17)
            world = FakeAoWorld(
                projects=[{"id": "proj-q2", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-q2",
                        project_id="proj-q2",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 23, 10, 15, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-q2",
                        project_id="proj-q2",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_failed,
                    ),
                ],
                turns_by_session={
                    "w-q2": [
                        _turn(
                            "turn-1",
                            "failed",
                            _utc(2026, 11, 23, 10, 14, 0),
                            t_failed,
                            QUOTA_ERROR_2311,
                        )
                    ]
                },
            )
            notifier = FakeNotifier()
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 19, 1),
            )
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 12, 29, 1),
            )
            self.assertEqual(len(world.send_calls), 1)

            # The quota-back turn fails again by quota with a new reset clock.
            new_failed = _utc(2026, 11, 23, 12, 29, 8)
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-q2",
                project_id="proj-q2",
                role="orchestrator",
                activity="idle",
                last_activity_at=new_failed,
            )
            world.turns_by_session["orch-q2"] = [
                _turn(
                    "turn-back-1",
                    "failed",
                    _utc(2026, 11, 23, 12, 29, 2),
                    new_failed,
                    QUOTA_ERROR_2311.replace("20:26:24", "21:00:00"),
                )
            ]
            again = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 12, 30, 1),
            )
            enters = [a for a in again.actions if a["event"] == "quota_wait_enter"]
            self.assertEqual(enters, [])
            updates = [a for a in again.actions if a["event"] == "quota_wait_update"]
            self.assertEqual(len(updates), 1)
            self.assertEqual(updates[0]["resume_at"], "2026-11-23T13:02:00Z")
            saved = Ledger.load(state_dir / "state.json")
            self.assertEqual(
                saved.quota.get("proj-q2").resume_at, _utc(2026, 11, 23, 13, 2, 0)
            )
            # A new hour updates the wait; the incident still sends one Telegram.
            self.assertEqual(len(notifier.messages), 1)

    def test_two_new_waits_keep_the_order_their_turns_appear(self) -> None:
        # The timeline records each project when its first qualifying turn appears.
        # Building the completions first moved a project with an older healthy turn
        # ahead of the project whose failure came first, and the Telegrams followed
        # that order.
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_a = _utc(2026, 11, 24, 9, 2, 0)
            healthy_b = _utc(2026, 11, 24, 8, 50, 0)
            failed_b = _utc(2026, 11, 24, 9, 3, 0)
            world = FakeAoWorld(
                projects=[
                    {"id": "proj-a", "repo": None},
                    {"id": "proj-b", "repo": None},
                ],
                sessions=[
                    _make_ao_session_json(
                        session_id="w-a",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_a,
                    ),
                    _make_ao_session_json(
                        session_id="w-b",
                        project_id="proj-b",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_b,
                    ),
                ],
                turns_by_session={
                    "w-a": [
                        _turn(
                            "turn-a",
                            "failed",
                            _utc(2026, 11, 24, 9, 1, 30),
                            failed_a,
                            QUOTA_ERROR_2411,
                        )
                    ],
                    "w-b": [
                        _turn(
                            "turn-b-healthy",
                            "completed",
                            _utc(2026, 11, 24, 8, 49, 30),
                            healthy_b,
                        ),
                        _turn(
                            "turn-b-quota",
                            "failed",
                            _utc(2026, 11, 24, 9, 2, 30),
                            failed_b,
                            QUOTA_ERROR_2411,
                        ),
                    ],
                },
            )
            notifier = FakeNotifier()
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 9, 4, 1),
            )
            notices = [m for m in notifier.messages if "Se acabó la cuota" in m]
            self.assertEqual(len(notices), 2, notifier.messages)
            self.assertIn("proj-a", notices[0])
            self.assertIn("proj-b", notices[1])


class TestTheWaitASavedTickReadsBack(unittest.TestCase):
    def test_run_tick_saves_a_wait_that_reads_back_frozen_with_tuple_turns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 23, 10, 18, 17)
            world = FakeAoWorld(
                projects=[{"id": "proj-q", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-q",
                        project_id="proj-q",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 23, 10, 15, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-q",
                        project_id="proj-q",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    ),
                ],
                turns_by_session={
                    "w-q": [
                        _turn(
                            "turn-frozen",
                            "failed",
                            _utc(2026, 11, 23, 10, 14, 0),
                            failed_at,
                            QUOTA_ERROR_2311,
                        )
                    ]
                },
            )
            notifier = FakeNotifier()
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 19, 1),
            )
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("Se acabó la cuota", notifier.messages[0])

            saved = Ledger.load(state_dir / "state.json").quota.get("proj-q")
            assert saved is not None
            self.assertIsInstance(saved.seen_turn_ids, tuple)
            self.assertEqual(saved.seen_turn_ids, ("turn-frozen",))
            self.assertIs(saved.kind, ProviderStopKind.QUOTA_WITH_TIME)
            with self.assertRaises(FrozenInstanceError):
                saved.notice_pending = True  # type: ignore[misc]

            # The file keeps the historical list shape.
            payload = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(
                payload["quota_wait"]["proj-q"]["seen_turn_ids"], ["turn-frozen"]
            )


if __name__ == "__main__":
    unittest.main()
