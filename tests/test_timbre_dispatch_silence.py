"""Silence, a busy coordinator and a send that must recover before the next tick."""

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
    def test_three_facts_in_single_tick_do_not_auto_silence_healthy_orchestrator(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            t_worker = _utc(2026, 11, 22, 10, 2, 0)
            t_tick1 = _utc(2026, 11, 22, 10, 5, 0)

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
                    _make_ao_session_json(
                        session_id="w-2",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_worker,
                    ),
                    _make_ao_session_json(
                        session_id="w-3",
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
                now=lambda: t_tick1,
            )
            self.assertEqual(len(world.send_calls), 3)
            self.assertEqual([a["event"] for a in r1.actions], ["sent", "sent", "sent"])
            self.assertEqual(notifier.messages, [])
            self.assertFalse(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))
            self.assertEqual(Ledger.load(state_dir / "state.json").attention.streak("proj-a"), 1)

            # Tick 2: still no wake, 4th fact -> sent, streak == 2
            world.sessions[1] = _make_ao_session_json(
                session_id="w-1",
                project_id="proj-a",
                role="worker",
                activity="idle",
                last_activity_at=_utc(2026, 11, 22, 10, 3, 0),
            )
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 22, 10, 6, 0),
            )
            self.assertEqual([a["event"] for a in r2.actions], ["sent"])
            self.assertEqual(Ledger.load(state_dir / "state.json").attention.streak("proj-a"), 2)

            # Tick 3: still no wake, 5th fact -> escalated_unresponsive and silenced
            world.sessions[2] = _make_ao_session_json(
                session_id="w-2",
                project_id="proj-a",
                role="worker",
                activity="idle",
                last_activity_at=_utc(2026, 11, 22, 10, 4, 0),
            )
            r3 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 22, 10, 7, 0),
            )
            self.assertEqual([a["event"] for a in r3.actions], ["escalated_unresponsive"])
            self.assertEqual(
                list(r3.actions[0]),
                [
                    "ts",
                    "event",
                    "project_id",
                    "orch_id",
                    "kind",
                    "fact_key",
                    "reason",
                    "notified",
                ],
            )
            self.assertTrue(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))

    def test_silence_rm_resets_unanswered_streak_and_allows_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            world = FakeAoWorld()
            notifier = FakeNotifier()

            for idx in range(1, 4):
                t_worker = t_orch + timedelta(minutes=idx)
                t_tick = t_worker + timedelta(minutes=3)
                world.sessions = [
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
                run_tick(
                    state_dir=state_dir,
                    machine="mac-test",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                    now=lambda t=t_tick: t,
                )

            self.assertTrue(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))
            self.assertEqual(len(notifier.messages), 1)

            buf = io.StringIO()
            rc = main(["silence", "rm", "proj-a", "--state-dir", td], stdout=buf)
            self.assertEqual(rc, EXIT_OK)
            state_after_rm = Ledger.load(state_dir / "state.json")
            self.assertEqual(state_after_rm.attention.streak("proj-a"), 0)
            self.assertFalse(state_after_rm.attention.waiting("proj-a"))

            # Next tick with new fact dispatches ao send without re-silencing
            t_worker4 = t_orch + timedelta(minutes=4)
            t_tick4 = t_worker4 + timedelta(minutes=3)
            world.sessions = [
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
                    last_activity_at=t_worker4,
                ),
            ]
            r4 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick4,
            )
            self.assertEqual([a["event"] for a in r4.actions], ["sent"])
            self.assertEqual(len(notifier.messages), 1)
            self.assertFalse(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))

        # Review Focus #5: silence rm when silence.json exists but state.json does NOT exist
        with tempfile.TemporaryDirectory() as td_no_state:
            sdir = Path(td_no_state)
            sil = SilenceStore()
            sil.add("proj-only-sil", "manual", _utc(2026, 11, 22, 10, 0, 0))
            sil.save(sdir / "silence.json")
            self.assertFalse((sdir / "state.json").exists())

            buf_rm = io.StringIO()
            rc_rm = main(["silence", "rm", "proj-only-sil", "--state-dir", td_no_state], stdout=buf_rm)
            self.assertEqual(rc_rm, EXIT_OK)
            self.assertFalse(SilenceStore.load(sdir / "silence.json").is_silenced("proj-only-sil"))
            self.assertFalse((sdir / "state.json").exists())

    def test_silence_mutations_respect_tick_lock_without_overwriting_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            t_worker = _utc(2026, 11, 22, 10, 2, 0)
            t_tick = _utc(2026, 11, 22, 10, 5, 0)

            # Seed silenced project with unanswered_streak == 2
            _seed_state(
                state_dir,
                unanswered_streak={"proj-a": 2},
                last_alert_check={
                    "proj-a": {
                        "fact_key": "f1:proj-a:w-old",
                        "sent_at": format_utc_timestamp(t_orch),
                        "orch_id": "orch-a",
                    }
                },
            )
            sil = SilenceStore()
            sil.add("proj-a", "orch_unresponsive_2_alerts", t_orch)
            sil.save(state_dir / "silence.json")

            tick_loaded_state = threading.Event()
            allow_tick_finish = threading.Event()
            tick_reports: list[Any] = []

            base_world = FakeAoWorld(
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

            def pausing_runner(cmd: list[str], timeout: float) -> CmdResult:
                if cmd[1:] == ["status", "--json"]:
                    tick_loaded_state.set()
                    allow_tick_finish.wait(timeout=5.0)
                return base_world(cmd, timeout)

            def run_bg_tick() -> None:
                tick_reports.append(
                    run_tick(
                        state_dir=state_dir,
                        machine="mac-test",
                        runner=pausing_runner,
                        notifier=FakeNotifier(),
                        ao_bin="ao",
                        now=lambda: t_tick,
                    )
                )

            t = threading.Thread(target=run_bg_tick)
            t.start()
            self.assertTrue(tick_loaded_state.wait(timeout=5.0))

            try:
                # While tick holds the OS lock after loading state, silence rm must return busy without mutating files
                buf_rm_busy = io.StringIO()
                rc_rm_busy = main(
                    ["silence", "rm", "proj-a", "--state-dir", td, "--json"],
                    stdout=buf_rm_busy,
                )
                self.assertEqual(rc_rm_busy, 1)
                rm_payload = json.loads(buf_rm_busy.getvalue())
                self.assertEqual(rm_payload["status"], "busy")
                self.assertTrue(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))
                self.assertEqual(
                    Ledger.load(state_dir / "state.json").attention.streak("proj-a"), 2
                )

                # silence add must also return busy without mutating silence.json
                buf_add_busy = io.StringIO()
                rc_add_busy = main(
                    ["silence", "add", "proj-b", "--state-dir", td],
                    stdout=buf_add_busy,
                )
                self.assertEqual(rc_add_busy, 1)
                self.assertIn("busy", buf_add_busy.getvalue().lower())
                self.assertFalse(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-b"))
            finally:
                allow_tick_finish.set()
                t.join(timeout=5.0)

            self.assertEqual(len(tick_reports), 1)
            self.assertEqual(tick_reports[0].status, "ok")

            # After tick finishes and releases the OS lock, silence rm succeeds and resets streak cleanly
            buf_rm_ok = io.StringIO()
            rc_rm_ok = main(
                ["silence", "rm", "proj-a", "--state-dir", td, "--json"],
                stdout=buf_rm_ok,
            )
            self.assertEqual(rc_rm_ok, EXIT_OK)
            self.assertFalse(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))
            state_after = Ledger.load(state_dir / "state.json")
            self.assertEqual(state_after.attention.streak("proj-a"), 0)
            self.assertFalse(state_after.attention.waiting("proj-a"))

            # Next tick dispatches without re-silencing
            rep_next = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=base_world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: t_tick + timedelta(minutes=1),
            )
            self.assertEqual([a["event"] for a in rep_next.actions], ["sent"])
            self.assertFalse(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))

    def test_a_failed_second_write_leaves_the_project_silenced_with_a_clean_streak(self) -> None:
        # The state write lands first; a disk failure while lifting the silence must
        # never re-activate the project on the stale streak it had when it was silenced.
        import timbre.store as store_mod

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            t_worker = _utc(2026, 11, 22, 10, 2, 0)
            t_tick = _utc(2026, 11, 22, 10, 5, 0)
            _seed_state(
                state_dir,
                unanswered_streak={"proj-a": 2},
                last_alert_check={
                    "proj-a": {
                        "fact_key": "f1:proj-a:w-old",
                        "sent_at": format_utc_timestamp(t_orch),
                        "orch_id": "orch-a",
                    }
                },
            )
            silenced = SilenceStore()
            silenced.add("proj-a", "orch_unresponsive_2_alerts", t_orch)
            silenced.save(state_dir / "silence.json")

            def sessions(worker_at: datetime) -> list[dict[str, Any]]:
                return [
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
                        last_activity_at=worker_at,
                    ),
                ]

            world = FakeAoWorld(sessions=sessions(t_worker))
            notifier = FakeNotifier()

            real_write = store_mod.atomic_write_text
            writes = {"count": 0}

            def failing_second_write(path: Path, text: str) -> None:
                writes["count"] += 1
                if writes["count"] == 2:
                    raise OSError("disk full")
                return real_write(path, text)

            with mock.patch.object(store_mod, "atomic_write_text", failing_second_write):
                with self.assertRaises(OSError):
                    main(["silence", "rm", "proj-a", "--state-dir", td])

            # The failure landed after the state write: the silence is still in force
            # and the streak is already clean.
            self.assertTrue(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))
            self.assertEqual(Ledger.load(state_dir / "state.json").attention.streak("proj-a"), 0)

            # The next tick keeps the project silenced instead of escalating on the old streak.
            r1 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick,
            )
            self.assertEqual([a["event"] for a in r1.actions], ["suppressed_silenced"])
            self.assertEqual(notifier.messages, [])
            self.assertEqual(Ledger.load(state_dir / "state.json").attention.streak("proj-a"), 0)

            # A healthy retry converges: the silence goes and the next fact dispatches cleanly.
            buf = io.StringIO()
            self.assertEqual(
                main(["silence", "rm", "proj-a", "--state-dir", td], stdout=buf), EXIT_OK
            )
            self.assertFalse(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))

            world.sessions = sessions(t_worker + timedelta(minutes=6))
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_worker + timedelta(minutes=9),
            )
            self.assertEqual([a["event"] for a in r2.actions], ["sent"])
            self.assertEqual(notifier.messages, [])

    def test_exited_orch_deferred_and_recover_only_respects_idle(self) -> None:
        t_orch = _utc(2026, 11, 22, 10, 0, 0)
        t_worker = _utc(2026, 11, 22, 10, 2, 0)
        t_tick = _utc(2026, 11, 22, 10, 5, 0)
        fk = f"f1:proj-a:w-1:{format_utc_timestamp(t_worker)}"
        cid = fact_client_message_id(fk)

        # 1. Non-terminated orchestrator with activity="exited" -> deferred_not_idle
        with tempfile.TemporaryDirectory() as td:
            world = FakeAoWorld(
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="exited",
                        is_terminated=False,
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
            rep = run_tick(
                state_dir=Path(td),
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: t_tick,
            )
            self.assertEqual([a["event"] for a in rep.actions], ["deferred_not_idle"])
            self.assertEqual(
                list(rep.actions[0]),
                ["ts", "event", "project_id", "orch_id", "kind", "fact_key", "activity"],
            )
            self.assertEqual(rep.actions[0]["activity"], "exited")
            self.assertEqual(world.send_calls, [])

        # 2. pending_send with active orchestrator -> deferred_active, zero sends
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            _seed_state(
                state_dir,
                sent_keys={
                    fk: {
                        "status": "pending_send",
                        "updated_at": format_utc_timestamp(t_tick - timedelta(minutes=1)),
                        "client_message_id": cid,
                        "orch_id": "orch-a",
                    }
                },
            )
            world = FakeAoWorld(
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="active",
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
            rep = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: t_tick,
            )
            self.assertEqual([a["event"] for a in rep.actions], ["deferred_active"])
            self.assertEqual(world.send_calls, [])

    def test_pending_send_recovers_from_transient_pre_daemon_failure(self) -> None:
        t_orch = _utc(2026, 11, 22, 10, 0, 0)
        t_worker = _utc(2026, 11, 22, 10, 2, 0)
        t_tick1 = _utc(2026, 11, 22, 10, 5, 0)
        fk = f"f1:proj-a:w-1:{format_utc_timestamp(t_worker)}"
        cid = fact_client_message_id(fk)

        # Case 1: not found in daemon -> clears pending_send and falls through to normal ao send
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            responses = [
                CmdResult(1, "", "transient ipc write error"),
                CmdResult(1, "", f"client-message-id {cid} not found in daemon"),
                CmdResult(0, "ok", ""),
            ]
            delivered_to_daemon = False

            def handle_send(cmd: list[str]) -> CmdResult:
                nonlocal delivered_to_daemon
                res = responses.pop(0)
                if res.returncode == 0 and "--message" in cmd:
                    delivered_to_daemon = True
                return res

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
                ],
                on_send=handle_send,
            )
            r1 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: t_tick1,
            )
            self.assertEqual([a["event"] for a in r1.actions], ["send_error"])
            self.assertEqual(
                list(r1.actions[0]),
                [
                    "ts",
                    "event",
                    "project_id",
                    "orch_id",
                    "kind",
                    "fact_key",
                    "client_message_id",
                    "returncode",
                    "detail",
                ],
            )
            self.assertEqual(Ledger.load(state_dir / "state.json").marks.status(fk), "pending_send")

            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: t_tick1 + timedelta(minutes=1),
            )
            self.assertTrue(delivered_to_daemon)
            self.assertEqual([a["event"] for a in r2.actions], ["recover_error", "sent"])
            self.assertEqual(
                list(r2.actions[0]),
                [
                    "ts",
                    "event",
                    "project_id",
                    "orch_id",
                    "kind",
                    "fact_key",
                    "client_message_id",
                    "returncode",
                    "detail",
                ],
            )
            self.assertEqual(Ledger.load(state_dir / "state.json").marks.status(fk), "sent")
            # Both recover-only and fallback normal send used the exact same deterministic cid
            self.assertIn(cid, world.send_calls[1])
            self.assertIn("--recover-only", world.send_calls[1])
            self.assertIn(cid, world.send_calls[2])
            self.assertIn("--message", world.send_calls[2])

        # Case 2: 2 consecutive non-"not found" recover errors clear pending_send and retry normal send
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            _seed_state(
                state_dir,
                sent_keys={
                    fk: {
                        "status": "pending_send",
                        "updated_at": format_utc_timestamp(t_tick1),
                        "client_message_id": cid,
                        "orch_id": "orch-a",
                    }
                },
            )
            responses2 = [
                CmdResult(1, "", "temporary rpc timeout"),
                CmdResult(1, "", "temporary rpc timeout"),
                CmdResult(0, "ok", ""),
            ]
            world2 = FakeAoWorld(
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
                ],
                on_send=lambda _cmd: responses2.pop(0),
            )
            ra = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world2,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: t_tick1 + timedelta(minutes=1),
            )
            self.assertEqual([a["event"] for a in ra.actions], ["recover_error"])
            self.assertEqual(
                Ledger.load(state_dir / "state.json").marks.get(fk).recover_failures, 1
            )

            rb = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world2,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: t_tick1 + timedelta(minutes=2),
            )
            self.assertEqual([a["event"] for a in rb.actions], ["recover_error", "sent"])
            self.assertEqual(Ledger.load(state_dir / "state.json").marks.status(fk), "sent")
            self.assertIn(cid, world2.send_calls[-1])
            self.assertIn("--message", world2.send_calls[-1])

    def test_a_failed_send_keeps_the_write_ahead_mark(self) -> None:
        t_orch = _utc(2026, 11, 22, 10, 0, 0)
        t_worker = _utc(2026, 11, 22, 10, 2, 0)
        t_tick = _utc(2026, 11, 22, 10, 5, 0)
        fk = f"f1:proj-a:w-1:{format_utc_timestamp(t_worker)}"
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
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
                ],
                send_returncode=1,
                send_stderr="ao send: transport error",
            )
            report = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: t_tick,
            )

            self.assertEqual([a["event"] for a in report.actions], ["send_error"])
            on_disk = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            mark = on_disk["sent_keys"][fk]
            self.assertEqual(
                list(mark),
                [
                    "status",
                    "updated_at",
                    "client_message_id",
                    "orch_id",
                    "covered",
                ],
            )


if __name__ == "__main__":
    unittest.main()
