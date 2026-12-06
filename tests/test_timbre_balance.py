"""A missing balance is not a quota: the kind comes from the error text."""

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


class TestBalanceIsNotQuota(unittest.TestCase):
    def test_the_real_1745_balance_waits_with_one_notice_touches_every_30_min_and_closes_healthy(
        self,
    ) -> None:
        # Real data: concentrador-71 failed at 17:45:37Z with "Insufficient balance"
        # carrying provider.quota. The notice must ask for a top-up and promise no
        # hour, the coordinator is touched every 30 minutes, repeat evidence never
        # spends a second notice, and the first healthy turn closes the incident.
        failed_at = _utc(2026, 11, 24, 17, 45, 37)
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        state_dir = Path(td.name)
        healthy_before = _utc(2026, 11, 24, 17, 40, 0)
        world = FakeAoWorld(
            ao_version="0.15.3",
            projects=[{"id": "concentrador", "repo": None}],
            sessions=[
                _make_ao_session_json(
                    session_id="concentrador-orch",
                    project_id="concentrador",
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=healthy_before,
                ),
                _make_ao_session_json(
                    session_id="concentrador-71",
                    project_id="concentrador",
                    role="worker",
                    activity="idle",
                    last_activity_at=failed_at,
                ),
            ],
            turns_by_session={
                "concentrador-orch": [
                    _turn(
                        "turn-orch-1740",
                        "completed",
                        _utc(2026, 11, 24, 17, 39, 0),
                        healthy_before,
                    )
                ],
                "concentrador-71": [
                    _turn(
                        "turn-71-balance",
                        "failed",
                        _utc(2026, 11, 24, 17, 45, 32),
                        failed_at,
                        BALANCE_ERROR_1745,
                    )
                ],
            },
        )
        notifier = FakeNotifier()
        sends: list[tuple[datetime, str]] = []
        world.on_send = lambda cmd: sends.append((now_holder[0], cmd[-1]))
        now_holder: list[datetime] = [_utc(2026, 11, 24, 17, 46, 1)]

        # Each touch wakes the coordinator: it retries and the provider answers the
        # same balance error, until the top-up lands after the third touch.
        retries = (
            (_utc(2026, 11, 24, 18, 16, 30), "failed"),
            (_utc(2026, 11, 24, 18, 46, 30), "failed"),
            (_utc(2026, 11, 24, 19, 16, 30), "completed"),
        )

        def advance_to(moment: datetime) -> None:
            turns = [
                _turn(
                    "turn-orch-1740",
                    "completed",
                    _utc(2026, 11, 24, 17, 39, 0),
                    healthy_before,
                )
            ]
            last_end = healthy_before
            for index, (end, state) in enumerate(retries, start=1):
                if end > moment:
                    break
                turns.append(
                    _turn(
                        f"turn-orch-retry-{index}",
                        state,
                        _utc(2026, 11, 24, end.hour, end.minute, 5),
                        end,
                        BALANCE_ERROR_1745 if state == "failed" else None,
                    )
                )
                last_end = end
            world.sessions[0] = _make_ao_session_json(
                session_id="concentrador-orch",
                project_id="concentrador",
                role="orchestrator",
                activity="idle",
                last_activity_at=last_end,
            )
            world.turns_by_session["concentrador-orch"] = turns

        moment = _utc(2026, 11, 24, 17, 46, 1)
        end_at = _utc(2026, 11, 24, 19, 20, 1)
        while moment <= end_at:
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

        events = [
            json.loads(line)
            for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        enters = [e for e in events if e.get("event") == "quota_wait_enter"]
        self.assertEqual(len(enters), 1)
        self.assertEqual(enters[0]["kind"], "balance")
        self.assertIsNone(enters[0]["resume_at"])
        self.assertEqual(enters[0]["provider"], "OpenCode")

        notices = notifier.messages
        self.assertEqual(len(notices), 1, notices)
        self.assertIn("Se acabó el saldo en OpenCode para concentrador", notices[0])
        self.assertIn("Recarga saldo; retomo solo cuando haya", notices[0])
        self.assertNotIn("Vancouver", notices[0])
        self.assertNotIn("04:06", notices[0])

        probe_times = [sent_at for sent_at, text in sends if "Q_quota_back" in text]
        self.assertEqual(
            probe_times,
            [
                _utc(2026, 11, 24, 18, 16, 1),
                _utc(2026, 11, 24, 18, 46, 1),
                _utc(2026, 11, 24, 19, 16, 1),
            ],
        )
        self.assertTrue(
            all("saldo en OpenCode" in text for _, text in sends),
            sends,
        )
        self.assertTrue(any("sin cambiar de modelo" in text for _, text in sends))

        state_after = Ledger.load(state_dir / "state.json")
        self.assertTrue(state_after.quota.is_empty())
        notified = [e for e in events if e.get("event") == "notified_david"]
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0]["kind"], "quota_wait")

    def test_a_bare_402_names_the_project_default_without_claiming_it_failed(self) -> None:
        # DeepSeek's own 402 text carries no provider name, so the notice offers the
        # project default as context. It must not say that account is the one that
        # failed: a worker can be spawned with a model of its own, and sending David
        # to top up the wrong account leaves the project stopped.
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 24, 19, 30, 5)
            world = FakeAoWorld(
                projects=[
                    {
                        "id": "concentrador",
                        "repo": None,
                        "config": {
                            "worker": {"agent": "opencode-v2", "agentConfig": {"model": "deepseek/deepseek-flash"}},
                            "orchestrator": {"agent": "opencode-v2", "agentConfig": {"model": "deepseek/deepseek-pro"}},
                        },
                    }
                ],
                sessions=[
                    _make_ao_session_json(
                        session_id="concentrador-78",
                        project_id="concentrador",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 19, 20, 0),
                    ),
                    _make_ao_session_json(
                        session_id="concentrador-79",
                        project_id="concentrador",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    ),
                ],
                turns_by_session={
                    "concentrador-79": [
                        _turn(
                            "turn-79-402",
                            "failed",
                            _utc(2026, 11, 24, 19, 30, 0),
                            failed_at,
                            'ACP session/prompt: {"code":-32603,"message":'
                            '"Internal error: 402 - Insufficient Balance"}',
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
                now=lambda: _utc(2026, 11, 24, 19, 31, 1),
            )
            self.assertEqual(len(notifier.messages), 1, notifier.messages)
            notice = notifier.messages[0]
            self.assertIn("Se acabó el saldo en concentrador (Timbre en Gon-PC).", notice)
            self.assertIn("Proveedor por defecto del proyecto: DeepSeek.", notice)
            self.assertNotIn("Se acabó el saldo en DeepSeek para concentrador", notice)
            self.assertIn("Recarga saldo; retomo solo cuando haya", notice)
            self.assertNotIn("Vancouver", notice)
            wait = Ledger.load(state_dir / "state.json").quota.get("concentrador")
            self.assertIsNone(wait.provider)
            self.assertEqual(wait.default_provider, "DeepSeek")

    def test_run_tick_saves_a_balance_wait_that_reads_back_frozen_with_tuple_turns(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 24, 19, 30, 5)
            world = FakeAoWorld(
                projects=[{"id": "proj-bal", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-bal",
                        project_id="proj-bal",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 19, 20, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-bal",
                        project_id="proj-bal",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    ),
                ],
                turns_by_session={
                    "w-bal": [
                        _turn(
                            "turn-bal-frozen",
                            "failed",
                            _utc(2026, 11, 24, 19, 30, 0),
                            failed_at,
                            BALANCE_ERROR_1745,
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
                now=lambda: _utc(2026, 11, 24, 19, 31, 1),
            )
            self.assertEqual(len(notifier.messages), 1, notifier.messages)
            self.assertIn("Recarga saldo", notifier.messages[0])

            saved = Ledger.load(state_dir / "state.json").quota.get("proj-bal")
            assert saved is not None
            self.assertIs(saved.kind, ProviderStopKind.BALANCE)
            self.assertIsInstance(saved.seen_turn_ids, tuple)
            self.assertEqual(saved.seen_turn_ids, ("turn-bal-frozen",))
            with self.assertRaises(FrozenInstanceError):
                saved.next_check = _utc(2026, 11, 24, 20, 0, 0)  # type: ignore[misc]

    def test_an_unreadable_project_model_leaves_the_notice_without_a_guess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 24, 19, 30, 5)
            world = FakeAoWorld(
                projects=[{"id": "proj-nomodel", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="w-nomodel",
                        project_id="proj-nomodel",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    )
                ],
                turns_by_session={
                    "w-nomodel": [
                        _turn(
                            "turn-nomodel",
                            "failed",
                            _utc(2026, 11, 24, 19, 30, 0),
                            failed_at,
                            'ACP session/prompt: {"code":-32603,"message":'
                            '"Internal error: 402 - Insufficient Balance"}',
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
                now=lambda: _utc(2026, 11, 24, 19, 31, 1),
            )
            self.assertEqual(len(notifier.messages), 1, notifier.messages)
            # No name to print, so it says the truth and never guesses one.
            self.assertIn("Se acabó el saldo en proj-nomodel", notifier.messages[0])
            self.assertNotIn("por defecto", notifier.messages[0])
            self.assertNotIn("DeepSeek", notifier.messages[0])

    def test_a_session_on_another_model_never_gets_its_account_confused_with_the_default(
        self,
    ) -> None:
        # Astra's round 2: the project default is opencode, but the worker ran
        # deepseek. The notice may not tell David to top up opencode.
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 24, 19, 30, 5)
            world = FakeAoWorld(
                projects=[
                    {
                        "id": "concentrador",
                        "repo": None,
                        "config": {
                            "worker": {"agentConfig": {"model": "opencode/gpt-6.2-sol"}},
                        },
                    }
                ],
                sessions=[
                    _make_ao_session_json(
                        session_id="w-deepseek",
                        project_id="concentrador",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    )
                ],
                turns_by_session={
                    "w-deepseek": [
                        _turn(
                            "turn-deepseek-402",
                            "failed",
                            _utc(2026, 11, 24, 19, 30, 0),
                            failed_at,
                            'ACP session/prompt: {"code":-32603,"message":'
                            '"Internal error: 402 - Insufficient Balance"}',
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
                now=lambda: _utc(2026, 11, 24, 19, 31, 1),
            )
            self.assertEqual(len(notifier.messages), 1, notifier.messages)
            notice = notifier.messages[0]
            self.assertNotIn("Se acabó el saldo en OpenCode", notice)
            self.assertIn("Proveedor por defecto del proyecto: OpenCode.", notice)
            self.assertIn("Recarga saldo", notice)

    def test_an_unreadable_hour_now_says_it_does_not_know_instead_of_promising(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 24, 10, 10, 37)
            world = FakeAoWorld(
                projects=[{"id": "proj-unknown", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-u",
                        project_id="proj-unknown",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 10, 5, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-u",
                        project_id="proj-unknown",
                        role="worker",
                        activity="idle",
                        last_activity_at=failed_at,
                    ),
                ],
                turns_by_session={
                    "w-u": [
                        _turn(
                            "turn-u-quota",
                            "failed",
                            _utc(2026, 11, 24, 10, 10, 30),
                            failed_at,
                            'ACP session/prompt: {"code":-32603,"message":'
                            '"Internal error: Usage limit reached for 5 hour."}',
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
                now=lambda: _utc(2026, 11, 24, 10, 11, 1),
            )
            self.assertEqual(len(notifier.messages), 1)
            text = notifier.messages[0]
            self.assertIn("No sé cuándo vuelve; pruebo cada 15 min.", text)
            self.assertNotIn("Retomo solo a las", text)
            self.assertNotIn("Vancouver", text)
            wait = Ledger.load(state_dir / "state.json").quota.get("proj-unknown")
            self.assertEqual(wait.kind.value, "unknown")
            self.assertEqual(wait.next_check, _utc(2026, 11, 24, 10, 25, 37))

    def test_f5_stays_quiet_while_a_balance_wait_last_and_still_fires_elsewhere(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            captured = _utc(2026, 11, 24, 17, 46, 1)
            quiet_since = _utc(2026, 11, 24, 14, 45, 37)
            world = FakeAoWorld(
                projects=[
                    {"id": "proj-balance", "repo": None},
                    {"id": "proj-other", "repo": None},
                ],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-balance",
                        project_id="proj-balance",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=quiet_since,
                    ),
                    _make_ao_session_json(
                        session_id="w-balance",
                        project_id="proj-balance",
                        role="worker",
                        activity="idle",
                        last_activity_at=quiet_since,
                    ),
                    _make_ao_session_json(
                        session_id="orch-other",
                        project_id="proj-other",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=quiet_since,
                    ),
                    _make_ao_session_json(
                        session_id="w-other",
                        project_id="proj-other",
                        role="worker",
                        activity="idle",
                        last_activity_at=quiet_since,
                    ),
                ],
                turns_by_session={
                    "orch-balance": [
                        _turn(
                            "turn-orch-balance-1440",
                            "completed",
                            _utc(2026, 11, 24, 14, 39, 0),
                            _utc(2026, 11, 24, 14, 40, 0),
                        )
                    ],
                    "w-balance": [
                        _turn(
                            "turn-balance",
                            "failed",
                            _utc(2026, 11, 24, 14, 45, 32),
                            quiet_since,
                            BALANCE_ERROR_1745,
                        )
                    ],
                },
            )
            notifier = FakeNotifier()
            sends: list[str] = []
            world.on_send = lambda cmd: sends.append(cmd[-1])
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: captured,
            )

            balance_notices = [m for m in notifier.messages if "Recarga saldo" in m]
            self.assertEqual(len(balance_notices), 1)
            f5_notices = [m for m in notifier.messages if "2 horas sin avance" in m]
            self.assertEqual(len(f5_notices), 1, notifier.messages)
            self.assertIn("proj-other", f5_notices[0])
            f5_sends = [text for text in sends if "F5_stalled_2h" in text]
            self.assertEqual(len(f5_sends), 1, sends)
            self.assertIn("(proj-other)", f5_sends[0])
            self.assertFalse(any("F5_stalled_2h (proj-balance)" in text for text in sends))

    def test_a_balance_error_upgrades_a_quota_wait_because_money_outranks_an_hour(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            quota_failed = _utc(2026, 11, 24, 8, 58, 7)
            world = FakeAoWorld(
                projects=[{"id": "proj-mix", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-mix",
                        project_id="proj-mix",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 8, 45, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-quota",
                        project_id="proj-mix",
                        role="worker",
                        activity="idle",
                        last_activity_at=quota_failed,
                    ),
                ],
                turns_by_session={
                    "w-quota": [
                        _turn(
                            "turn-mix-quota",
                            "failed",
                            _utc(2026, 11, 24, 7, 21, 51),
                            quota_failed,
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
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("04:06", notifier.messages[0])

            # Five minutes later a second worker of the same project comes back with
            # an empty account: the hour cannot be honoured, so David hears money.
            balance_failed = _utc(2026, 11, 24, 9, 4, 0)
            world.sessions.append(
                _make_ao_session_json(
                    session_id="w-balance",
                    project_id="proj-mix",
                    role="worker",
                    activity="idle",
                    last_activity_at=balance_failed,
                )
            )
            world.turns_by_session["w-balance"] = [
                _turn(
                    "turn-mix-balance",
                    "failed",
                    _utc(2026, 11, 24, 9, 3, 55),
                    balance_failed,
                    BALANCE_ERROR_1745,
                )
            ]
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 9, 5, 1),
            )
            self.assertEqual(len(notifier.messages), 2, notifier.messages)
            self.assertIn("Recarga saldo", notifier.messages[1])
            self.assertNotIn("04:06", notifier.messages[1])
            wait = Ledger.load(state_dir / "state.json").quota.get("proj-mix")
            self.assertEqual(wait.kind.value, "balance")
            self.assertIsNone(wait.resume_at)
            self.assertEqual(wait.next_check, _utc(2026, 11, 24, 9, 35, 1))


if __name__ == "__main__":
    unittest.main()
