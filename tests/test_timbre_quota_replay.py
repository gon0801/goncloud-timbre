"""Quota replays of real nights, and a retry that keeps the probe cadence."""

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


class TestQuotaWakeAndReplay(unittest.TestCase):
    def test_a_lost_coordinator_keeps_the_wait_and_sends_one_probe_on_return(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_failed = _utc(2026, 11, 23, 10, 18, 17)
            world = FakeAoWorld(
                projects=[{"id": "proj-gone", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-g",
                        project_id="proj-gone",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 23, 10, 15, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-g",
                        project_id="proj-gone",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_failed,
                    ),
                ],
                turns_by_session={
                    "w-g": [
                        _turn(
                            "turn-gone",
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
            self.assertEqual(len(notifier.messages), 1)

            # The coordinator disappears before the probe. The incident is a
            # project state: it stays, and nothing sounds while nobody is there.
            world.sessions = [world.sessions[1]]
            for minute in (34, 35, 36):
                run_tick(
                    state_dir=state_dir,
                    machine="gon-pc",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                    now=lambda minute=minute: _utc(2026, 11, 23, 10, minute, 1),
                )
            self.assertEqual(world.send_calls, [])
            self.assertEqual(len(notifier.messages), 1)
            saved = Ledger.load(state_dir / "state.json")
            self.assertIn("proj-gone", saved.quota)

            # The coordinator is back: one probe, then the next one is 15 min out.
            world.sessions = [
                _make_ao_session_json(
                    session_id="orch-g2",
                    project_id="proj-gone",
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=_utc(2026, 11, 23, 10, 37, 0),
                ),
                world.sessions[0],
            ]
            world.turns_by_session["orch-g2"] = []
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 38, 1),
            )
            self.assertEqual(len(world.send_calls), 1)
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 10, 39, 1),
            )
            self.assertEqual(len(world.send_calls), 1)
            self.assertEqual(len(notifier.messages), 1)

    def test_a_turn_queued_before_the_failure_and_completed_after_closes_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 23, 8, 58, 7)
            world = FakeAoWorld(
                projects=[{"id": "proj-q3", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-q3",
                        project_id="proj-q3",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 23, 9, 2, 30),
                    ),
                    _make_ao_session_json(
                        session_id="w-q3",
                        project_id="proj-q3",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    ),
                ],
                turns_by_session={
                    "orch-q3": [
                        # Requested before the failure, answered and finished after it.
                        _turn(
                            "turn-queued",
                            "completed",
                            _utc(2026, 11, 23, 8, 57, 0),
                            _utc(2026, 11, 23, 9, 2, 0),
                        )
                    ],
                    "w-q3": [
                        _turn(
                            "turn-q3-quota",
                            "failed",
                            _utc(2026, 11, 23, 8, 50, 0),
                            failed_at,
                            QUOTA_ERROR_2311,
                        )
                    ],
                },
            )
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 23, 9, 3, 1),
            )
            self.assertEqual(notifier.messages, [])
            self.assertEqual(world.send_calls, [])
            self.assertTrue(Ledger.load(state_dir / "state.json").quota.is_empty())
            self.assertFalse(
                any(a["event"] == "quota_wait_enter" for a in report.actions)
            )

    def test_two_failures_in_one_tick_keep_the_hour_that_can_be_read(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            with_hour = _utc(2026, 11, 24, 8, 58, 7)
            without_hour = _utc(2026, 11, 24, 9, 0, 20)
            world = FakeAoWorld(
                projects=[{"id": "proj-two", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-two",
                        project_id="proj-two",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 8, 45, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-old",
                        project_id="proj-two",
                        role="worker",
                        activity="idle",
                        last_activity_at=with_hour,
                    ),
                    _make_ao_session_json(
                        session_id="w-new",
                        project_id="proj-two",
                        role="worker",
                        activity="idle",
                        last_activity_at=without_hour,
                    ),
                ],
                turns_by_session={
                    "w-old": [
                        _turn(
                            "turn-with-hour",
                            "failed",
                            _utc(2026, 11, 24, 7, 21, 51),
                            with_hour,
                            QUOTA_ERROR_2411,
                        )
                    ],
                    "w-new": [
                        _turn(
                            "turn-no-hour",
                            "failed",
                            _utc(2026, 11, 24, 8, 59, 0),
                            without_hour,
                            "Usage limit reached for 5 hour.",
                        )
                    ],
                },
            )
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 9, 1, 1),
            )
            enters = [a for a in report.actions if a["event"] == "quota_wait_enter"]
            self.assertEqual(len(enters), 1)
            self.assertEqual(enters[0]["resume_at"], "2026-11-24T11:06:11Z")
            self.assertEqual(enters[0]["turn_id"], "turn-no-hour")
            wait = Ledger.load(state_dir / "state.json").quota.get("proj-two")
            self.assertEqual(wait.resume_at, _utc(2026, 11, 24, 11, 6, 11))
            self.assertEqual(wait.since, with_hour)
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("04:06", notifier.messages[0])

    def test_a_retry_without_an_hour_keeps_the_probe_cadence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 24, 8, 58, 7)
            world = FakeAoWorld(
                projects=[{"id": "proj-spent", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-s2",
                        project_id="proj-spent",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 8, 45, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-s2",
                        project_id="proj-spent",
                        role="worker",
                        activity="active",
                        last_activity_at=failed_at,
                    ),
                ],
                turns_by_session={
                    "w-s2": [
                        _turn(
                            "turn-spent",
                            "failed",
                            _utc(2026, 11, 24, 7, 21, 51),
                            failed_at,
                            QUOTA_ERROR_2411,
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
                now=lambda: _utc(2026, 11, 24, 8, 59, 1),
            )
            probe = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 11, 7, 1),
            )
            self.assertEqual(len(world.send_calls), 1)

            # The probe's turn fails in five seconds with no hour. The hour we
            # already spent must not schedule the next probe for right now.
            retry_failed = _utc(2026, 11, 24, 11, 7, 5)
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-s2",
                project_id="proj-spent",
                role="orchestrator",
                activity="idle",
                last_activity_at=retry_failed,
            )
            world.turns_by_session["orch-s2"] = [
                _turn(
                    "turn-spent-retry",
                    "failed",
                    _utc(2026, 11, 24, 11, 7, 2),
                    retry_failed,
                    "Usage limit reached for 5 hour.",
                )
            ]
            after = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 11, 8, 1),
            )
            self.assertEqual(len(world.send_calls), 1)
            self.assertFalse(any(a["event"] == "sent" for a in after.actions))
            wait = Ledger.load(state_dir / "state.json").quota.get("proj-spent")
            # Keep the deadline measured from the last probe, even if a
            # subsequent tick sees a new failure without a usable hour.
            self.assertEqual(wait.next_check, _utc(2026, 11, 24, 11, 22, 1))
            self.assertEqual(len(notifier.messages), 1)

    def test_a_success_between_two_failures_starts_a_new_incident(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[{"id": "proj-split", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-sp",
                        project_id="proj-split",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 9, 1, 30),
                    ),
                    _make_ao_session_json(
                        session_id="w-old2",
                        project_id="proj-split",
                        role="worker",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 9, 0, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-new2",
                        project_id="proj-split",
                        role="worker",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 9, 2, 0),
                    ),
                ],
                turns_by_session={
                    "orch-sp": [
                        _turn(
                            "turn-between",
                            "completed",
                            _utc(2026, 11, 24, 8, 58, 0),
                            _utc(2026, 11, 24, 9, 1, 0),
                        )
                    ],
                    "w-old2": [
                        _turn(
                            "turn-old2",
                            "failed",
                            _utc(2026, 11, 24, 8, 50, 0),
                            _utc(2026, 11, 24, 9, 0, 0),
                            QUOTA_ERROR_2411,
                        )
                    ],
                    "w-new2": [
                        _turn(
                            "turn-new2",
                            "failed",
                            _utc(2026, 11, 24, 9, 1, 0),
                            _utc(2026, 11, 24, 9, 2, 0),
                            "Usage limit reached for 5 hour.",
                        )
                    ],
                },
            )
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 9, 3, 1),
            )
            enters = [a for a in report.actions if a["event"] == "quota_wait_enter"]
            self.assertEqual(len(enters), 1)
            self.assertEqual(enters[0]["turn_id"], "turn-new2")
            wait = Ledger.load(state_dir / "state.json").quota.get("proj-split")
            self.assertEqual(wait.since, _utc(2026, 11, 24, 9, 2, 0))
            self.assertIsNone(wait.resume_at)
            self.assertEqual(len(notifier.messages), 1)

    def test_a_wait_from_the_older_reader_adopts_the_hour_now_visible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 24, 8, 58, 7)
            _seed_state(
                state_dir,
                quota_wait={
                    "proj-old": QuotaWait(
                        since=failed_at,
                        source_session_id="w-old3",
                        source_turn_id="turn-old3",
                        resume_at=None,
                        next_check=_utc(2026, 11, 24, 9, 13, 7),
                        seen_turn_ids=["turn-old3"],
                    )
                },
            )
            world = FakeAoWorld(
                projects=[{"id": "proj-old", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-o",
                        project_id="proj-old",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 8, 45, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-old3",
                        project_id="proj-old",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    ),
                ],
                turns_by_session={
                    "w-old3": [
                        _turn(
                            "turn-old3",
                            "failed",
                            _utc(2026, 11, 24, 7, 21, 51),
                            failed_at,
                            QUOTA_ERROR_2411,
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
                now=lambda: _utc(2026, 11, 24, 9, 1, 1),
            )
            self.assertEqual(world.send_calls, [])
            self.assertTrue(any(a["event"] == "quota_wait_update" for a in report.actions))
            wait = Ledger.load(state_dir / "state.json").quota.get("proj-old")
            self.assertEqual(wait.resume_at, _utc(2026, 11, 24, 11, 6, 11))
            self.assertEqual(wait.next_check, _utc(2026, 11, 24, 11, 6, 11))
            self.assertEqual(len(notifier.messages), 0)

    def test_replay_of_the_real_night_2411_one_notice_and_one_wait(self) -> None:
        # Real data: goncloud-orbit-36 failed at 08:58:07Z with a reset at
        # 2026-11-24 19:04:11 (UTC+8), so 11:04:11Z + 2 min. The coordinator then
        # retried by quota every ~16 min until the hour. One Telegram, no touches
        # before the hour, one Q_quota_back right after it.
        failed_at = _utc(2026, 11, 24, 8, 58, 7)
        quota_return = _utc(2026, 11, 24, 11, 6, 11)
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        state_dir = Path(td.name)
        world = FakeAoWorld(
            ao_version="0.15.3",
            projects=[{"id": "goncloud-orbit", "repo": None}],
            sessions=[
                _make_ao_session_json(
                    session_id="goncloud-orbit-32",
                    project_id="goncloud-orbit",
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=_utc(2026, 11, 24, 8, 45, 0),
                ),
                _make_ao_session_json(
                    session_id="goncloud-orbit-36",
                    project_id="goncloud-orbit",
                    role="worker",
                    activity="active",
                    last_activity_at=failed_at,
                ),
            ],
            turns_by_session={
                "goncloud-orbit-32": [
                    _turn(
                        "turn-32-0845",
                        "completed",
                        _utc(2026, 11, 24, 8, 40, 0),
                        _utc(2026, 11, 24, 8, 45, 0),
                    )
                ],
                "goncloud-orbit-36": [
                    _turn(
                        "turn-36-quota",
                        "failed",
                        _utc(2026, 11, 24, 7, 21, 51),
                        failed_at,
                        QUOTA_ERROR_2411,
                    )
                ],
            },
        )
        notifier = FakeNotifier()
        sends: list[tuple[datetime, str]] = []
        now_holder: list[datetime] = [_utc(2026, 11, 24, 8, 50, 1)]

        def record_send(cmd: list[str]) -> None:
            sends.append((now_holder[0], cmd[-1]))

        world.on_send = record_send

        retry_times = (
            _utc(2026, 11, 24, 9, 14, 10),
            _utc(2026, 11, 24, 9, 30, 10),
            _utc(2026, 11, 24, 9, 46, 10),
            _utc(2026, 11, 24, 10, 2, 9),
            _utc(2026, 11, 24, 10, 18, 10),
            _utc(2026, 11, 24, 10, 34, 11),
            _utc(2026, 11, 24, 10, 50, 10),
            _utc(2026, 11, 24, 11, 6, 9),
        )

        def advance_to(moment: datetime) -> None:
            failed = [t for t in retry_times if t <= moment]
            if failed:
                last = failed[-1]
                world.sessions[0] = _make_ao_session_json(
                    session_id="goncloud-orbit-32",
                    project_id="goncloud-orbit",
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=last,
                )
                world.turns_by_session["goncloud-orbit-32"] = [
                    _turn(
                        f"turn-32-quota-{len(failed)}",
                        "failed",
                        last - timedelta(seconds=5),
                        last,
                        QUOTA_ERROR_2411,
                    )
                ]
            if moment >= _utc(2026, 11, 24, 11, 9, 0):
                woke = _utc(2026, 11, 24, 11, 8, 30)
                world.sessions[0] = _make_ao_session_json(
                    session_id="goncloud-orbit-32",
                    project_id="goncloud-orbit",
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=woke,
                )
                world.turns_by_session["goncloud-orbit-32"] = [
                    _turn(
                        "turn-32-healthy",
                        "completed",
                        _utc(2026, 11, 24, 11, 7, 10),
                        woke,
                    )
                ]

        moment = _utc(2026, 11, 24, 8, 50, 1)
        end = _utc(2026, 11, 24, 11, 12, 1)
        while moment <= end:
            advance_to(moment)
            now_holder[0] = moment
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda moment=moment: moment,
            )
            moment += timedelta(minutes=1)

        log_lines = [
            json.loads(line)
            for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        entries = [e for e in log_lines if e.get("event") == "quota_wait_enter"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["resume_at"], "2026-11-24T11:06:11Z")
        self.assertEqual(entries[0]["tz"], "UTC+8")

        early = [s for s in sends if s[0] < quota_return]
        self.assertEqual(early, [], "no touch before the hour plus grace")
        quota_sends = [s for s in sends if "Q_quota_back" in s[1]]
        self.assertEqual(len(quota_sends), 1)
        self.assertGreaterEqual(quota_sends[0][0], quota_return)
        self.assertLessEqual(
            quota_sends[0][0], _utc(2026, 11, 24, 11, 7, 11)
        )

        notices = [m for m in notifier.messages if "Se acabó la cuota" in m]
        self.assertEqual(len(notices), 1)
        self.assertIn("04:06", notices[0])
        self.assertIn("Vancouver", notices[0])

        state_after = Ledger.load(state_dir / "state.json")
        self.assertTrue(state_after.quota.is_empty())

    def test_replay_of_the_real_night_2311_1015z_to_1450z(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_turn_at = _utc(2026, 11, 23, 10, 18, 17)
            failed_orch_at = _utc(2026, 11, 23, 10, 21, 6)
            quota_return = _utc(2026, 11, 23, 12, 26, 24)
            orch_idle_at = _utc(2026, 11, 23, 10, 15, 11)
            world = FakeAoWorld(
                projects=[{"id": "goncloud-orbit", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="goncloud-orbit-32",
                        project_id="goncloud-orbit",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=orch_idle_at,
                    ),
                    _make_ao_session_json(
                        session_id="goncloud-orbit-34",
                        project_id="goncloud-orbit",
                        role="worker",
                        activity="active",
                        last_activity_at=_utc(2026, 11, 23, 10, 15, 11),
                    ),
                ],
                turns_by_session={
                    "goncloud-orbit-32": [
                        _turn(
                            "turn-32-1013",
                            "completed",
                            _utc(2026, 11, 23, 10, 13, 7),
                            orch_idle_at,
                        )
                    ],
                    "goncloud-orbit-34": [
                        _turn(
                            "turn-34-quota",
                            "failed",
                            _utc(2026, 11, 23, 10, 14, 29),
                            failed_turn_at,
                            QUOTA_ERROR_2311,
                        )
                    ],
                },
            )
            notifier = FakeNotifier()
            sends: list[tuple[datetime, str]] = []

            def record_send(cmd: list[str]) -> None:
                sends.append((now_holder[0], cmd[-1]))

            now_holder: list[datetime] = [_utc(2026, 11, 23, 10, 15, 1)]

            def advance_to(moment: datetime) -> None:
                if moment < failed_turn_at:
                    world.sessions[1] = _make_ao_session_json(
                        session_id="goncloud-orbit-34",
                        project_id="goncloud-orbit",
                        role="worker",
                        activity="active",
                        last_activity_at=moment - timedelta(seconds=30),
                    )
                elif moment < quota_return + timedelta(minutes=2):
                    world.sessions[1] = _make_ao_session_json(
                        session_id="goncloud-orbit-34",
                        project_id="goncloud-orbit",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_turn_at,
                    )
                if failed_orch_at <= moment < _utc(2026, 11, 23, 12, 30, 0):
                    # The real coordinator turn also failed by quota at 10:21:06.
                    world.sessions[0] = _make_ao_session_json(
                        session_id="goncloud-orbit-32",
                        project_id="goncloud-orbit",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=failed_orch_at,
                    )
                    world.turns_by_session["goncloud-orbit-32"] = [
                        _turn(
                            "turn-32-quota",
                            "failed",
                            _utc(2026, 11, 23, 10, 21, 5),
                            failed_orch_at,
                            QUOTA_ERROR_2311,
                        )
                    ]
                if moment >= _utc(2026, 11, 23, 12, 30, 0):
                    woke_at = _utc(2026, 11, 23, 12, 29, 10)
                    world.sessions[0] = _make_ao_session_json(
                        session_id="goncloud-orbit-32",
                        project_id="goncloud-orbit",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=woke_at,
                    )
                    world.turns_by_session["goncloud-orbit-32"] = [
                        _turn(
                            "turn-32-back",
                            "completed",
                            _utc(2026, 11, 23, 12, 29, 2),
                            woke_at,
                        )
                    ]

            world.on_send = record_send
            moment = _utc(2026, 11, 23, 10, 15, 1)
            end = _utc(2026, 11, 23, 14, 50, 1)
            while moment <= end:
                advance_to(moment)
                now_holder[0] = moment
                run_tick(
                    state_dir=state_dir,
                    machine="gon-pc",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                    now=lambda moment=moment: moment,
                )
                moment += timedelta(minutes=1)

            log_lines = [
                json.loads(line)
                for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            ]

            early_sends = [s for s in sends if s[0] < _utc(2026, 11, 23, 12, 28, 0)]
            self.assertEqual(early_sends, [])

            quota_sends = [s for s in sends if "Q_quota_back" in s[1]]
            self.assertEqual(len(quota_sends), 1)
            sent_at = quota_sends[0][0]
            self.assertGreaterEqual(sent_at, _utc(2026, 11, 23, 12, 28, 0))
            self.assertLessEqual(sent_at, _utc(2026, 11, 23, 12, 30, 0))
            self.assertLessEqual(
                (sent_at - _utc(2026, 11, 23, 12, 28, 24)).total_seconds(), 120
            )
            f5_sends = [s for s in sends if "F5_stalled_2h" in s[1]]
            self.assertTrue(all(moment >= _utc(2026, 11, 23, 14, 29, 0) for moment, _ in f5_sends))

            enters = [e for e in log_lines if e.get("event") == "quota_wait_enter"]
            self.assertEqual(len(enters), 1)
            self.assertEqual(enters[0]["resume_at"], "2026-11-23T12:28:24Z")

            early_wakes = [
                e
                for e in log_lines
                if e.get("event") == "wake_confirmed"
                and e["ts"] < "2026-11-23T12:28:00"
            ]
            self.assertEqual(early_wakes, [])
            confirmed = [e for e in log_lines if e.get("event") == "wake_confirmed"]
            self.assertEqual(len(confirmed), 1)
            self.assertGreaterEqual(confirmed[0]["ts"], "2026-11-23T12:29:00")

            quota_notices = [
                m for m in notifier.messages if "Se acabó la cuota" in m
            ]
            self.assertEqual(len(quota_notices), 1)
            self.assertIn("05:28", quota_notices[0])
            # No David alert precedes the single quota notice.
            self.assertTrue(notifier.messages[0].startswith("Se acabó la cuota en goncloud-orbit"))
            self.assertIn("Se acabó la cuota", notifier.messages[0])
            final_state = Ledger.load(state_dir / "state.json")
            self.assertTrue(final_state.quota.is_empty())
            self.assertEqual(
                sorted(final_state.quota.answered_for("goncloud-orbit")),
                ["turn-32-quota", "turn-34-quota"],
            )

            stop_after_return = (sent_at - quota_return).total_seconds()
            self.assertLessEqual(stop_after_return, 180)
            self.assertGreater(stop_after_return, 0)
            # Old behaviour: 12:26:24Z to 14:46:32Z = 2h20m08s.
            self.assertLess(stop_after_return, 2 * 3600 + 20 * 60 + 8)


if __name__ == "__main__":
    unittest.main()
