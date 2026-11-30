"""The tick delivers, recovers and defers: the first half of the dispatch flows."""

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
    def test_normal_send_write_ahead_dedupe_and_wake_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            t_worker = _utc(2026, 11, 22, 10, 2, 0)
            t_tick1 = _utc(2026, 11, 22, 10, 5, 0)

            saw_pending_on_disk: list[str] = []

            def inspect_wal(_cmd: list[str]) -> None:
                on_disk = Ledger.load(state_dir / "state.json")
                fk = f"f1:proj-a:w-1:{format_utc_timestamp(t_worker)}"
                saw_pending_on_disk.append(on_disk.marks.status(fk) or "")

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
                on_send=inspect_wal,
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
            self.assertEqual(r1.status, "ok")
            self.assertEqual(r1.hechos_count, 1)
            self.assertEqual(saw_pending_on_disk, ["pending_send"])
            self.assertEqual(len(world.send_calls), 1)
            expected_fk = f"f1:proj-a:w-1:{format_utc_timestamp(t_worker)}"
            expected_cid = fact_client_message_id(expected_fk)
            self.assertIn("--steer", world.send_calls[0])
            self.assertIn("--client-message-id", world.send_calls[0])
            self.assertIn(expected_cid, world.send_calls[0])
            self.assertEqual(r1.actions[0]["event"], "sent")
            self.assertEqual(
                list(r1.actions[0]),
                ["ts", "event", "project_id", "orch_id", "kind", "fact_key", "client_message_id"],
            )

            saved = Ledger.load(state_dir / "state.json")
            self.assertEqual(saved.marks.status(expected_fk), "sent")
            self.assertEqual(saved.attention.streak("proj-a"), 1)

            # Repeat tick with identical state -> must NOT re-send
            t_tick2 = _utc(2026, 11, 22, 10, 6, 0)
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick2,
            )
            self.assertEqual(r2.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            self.assertEqual(r2.actions, ())

            # Orchestrator wakes up at 10:05:42 -> wake_confirmed with wake_latency_s=42 & streak reset
            t_orch_woke = _utc(2026, 11, 22, 10, 5, 42)
            t_tick3 = _utc(2026, 11, 22, 10, 7, 0)
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-a",
                project_id="proj-a",
                role="orchestrator",
                activity="idle",
                last_activity_at=t_orch_woke,
            )
            r3 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick3,
            )
            self.assertEqual(r3.status, "ok")
            wake_events = [a for a in r3.actions if a["event"] == "wake_confirmed"]
            self.assertEqual(len(wake_events), 1)
            self.assertEqual(wake_events[0]["wake_latency_s"], 42)

            saved_after = Ledger.load(state_dir / "state.json")
            self.assertEqual(saved_after.attention.streak("proj-a"), 0)
            self.assertFalse(saved_after.attention.waiting("proj-a"))

            log_lines = [
                json.loads(line)
                for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertTrue(
                any(ev["event"] == "wake_confirmed" and ev["wake_latency_s"] == 42 for ev in log_lines)
            )

    def test_crash_recovery_uses_recover_only_without_second_message(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            t_worker = _utc(2026, 11, 22, 10, 2, 0)
            t_tick = _utc(2026, 11, 22, 10, 5, 0)

            fk = f"f1:proj-a:w-1:{format_utc_timestamp(t_worker)}"
            cid = fact_client_message_id(fk)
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

            report = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            call = world.send_calls[0]
            self.assertIn("--steer", call)
            self.assertIn("--recover-only", call)
            self.assertIn("--client-message-id", call)
            self.assertIn(cid, call)
            self.assertNotIn("--message", call)
            self.assertEqual(report.actions[0]["event"], "recovered")
            self.assertEqual(
                list(report.actions[0]),
                ["ts", "event", "project_id", "orch_id", "kind", "fact_key", "client_message_id"],
            )

            after = Ledger.load(state_dir / "state.json")
            self.assertEqual(after.marks.status(fk), "sent")
            self.assertEqual(after.attention.streak("proj-a"), 1)

            # Next tick does not call ao send again
            run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick + timedelta(minutes=1),
            )
            self.assertEqual(len(world.send_calls), 1)

    def test_active_orchestrator_defers_with_zero_quota_then_sends_when_idle(self) -> None:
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
            notifier = FakeNotifier()

            r1 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick1,
            )
            self.assertEqual(len(world.send_calls), 0)
            self.assertEqual(r1.actions[0]["event"], "deferred_active")
            self.assertEqual(
                list(r1.actions[0]),
                ["ts", "event", "project_id", "orch_id", "kind", "fact_key"],
            )
            s1 = Ledger.load(state_dir / "state.json")
            self.assertEqual(s1.attention.streak("proj-a"), 0)
            self.assertEqual(len(s1.marks), 0)

            # Orchestrator becomes idle -> now it sends
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-a",
                project_id="proj-a",
                role="orchestrator",
                activity="idle",
                last_activity_at=t_orch,
            )
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick1 + timedelta(minutes=1),
            )
            self.assertEqual(len(world.send_calls), 1)
            self.assertEqual(r2.actions[0]["event"], "sent")

    def test_two_unanswered_alerts_escalates_and_silences_on_third(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            world = FakeAoWorld()
            notifier = FakeNotifier()

            # Orchestrator NEVER moves (t_orch stays fixed across 3 distinct worker facts)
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
                rep = run_tick(
                    state_dir=state_dir,
                    machine="mac-test",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                    now=lambda t=t_tick: t,
                )
                if idx <= 2:
                    self.assertEqual(rep.actions[-1]["event"], "sent")
                else:
                    self.assertEqual(rep.actions[-1]["event"], "escalated_unresponsive")

            self.assertEqual(len(world.send_calls), 2)
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("2 avisos seguidos", notifier.messages[0])
            self.assertIn("timbre silence rm proj-a", notifier.messages[0])

            silence = SilenceStore.load(state_dir / "silence.json")
            self.assertTrue(silence.is_silenced("proj-a"))
            self.assertEqual(silence.entries["proj-a"]["reason"], "orch_unresponsive_2_alerts")

    def test_one_escalation_per_project_per_tick(self) -> None:
        """B4: two notices of an already-unanswered project in one tick escalate once, not twice."""
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            t_tick = _utc(2026, 11, 22, 10, 10, 0)
            _seed_state(state_dir, unanswered_streak={"proj-a": 2})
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
                        last_activity_at=t_orch + timedelta(minutes=1),
                    ),
                    _make_ao_session_json(
                        session_id="w-2",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_orch + timedelta(minutes=2),
                    ),
                ]
            )
            notifier = FakeNotifier()

            rep = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick,
            )

            events = [action["event"] for action in rep.actions]
            self.assertEqual(rep.status, "ok")
            self.assertEqual(events.count("escalated_unresponsive"), 1)
            self.assertEqual(events.count("suppressed_silenced"), 1)
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("2 avisos seguidos", notifier.messages[0])
            self.assertEqual(world.send_calls, [])
            silence = SilenceStore.load(state_dir / "silence.json")
            self.assertEqual(silence.entries["proj-a"]["reason"], "orch_unresponsive_2_alerts")

    def test_f4_and_f5_notify_david_directly_and_retry_pending_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_old = _utc(2026, 11, 22, 7, 0, 0)
            t_tick1 = _utc(2026, 11, 22, 10, 0, 0)

            world = FakeAoWorld(
                projects=[
                    {"id": "proj-f4", "repo": None},
                    {"id": "proj-f5", "repo": None},
                ],
                sessions=[
                    # proj-f4: terminated orchestrator + live worker -> F4_orch_terminated
                    _make_ao_session_json(
                        session_id="orch-f4",
                        project_id="proj-f4",
                        role="orchestrator",
                        activity="exited",
                        status="exited",
                        is_terminated=True,
                        last_activity_at=t_tick1 - timedelta(minutes=5),
                    ),
                    _make_ao_session_json(
                        session_id="w-f4",
                        project_id="proj-f4",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_tick1 - timedelta(minutes=1),
                    ),
                    # proj-f5: live orchestrator + live worker all quiet for 3h -> F5_stalled_2h
                    _make_ao_session_json(
                        session_id="orch-f5",
                        project_id="proj-f5",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t_old,
                    ),
                    _make_ao_session_json(
                        session_id="w-f5",
                        project_id="proj-f5",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_old,
                    ),
                ],
            )
            notifier = FakeNotifier(ok=False, detail="ssh connection refused")

            # Tick 1: notifier fails -> queued in pending_david_alerts, one F5 nudge to the orchestrator
            r1 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick1,
            )
            self.assertEqual(r1.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            self.assertIn("F5_stalled_2h", world.send_calls[0][-1])
            self.assertIn("2 h sin avance", world.send_calls[0][-1])
            self.assertEqual(len(notifier.messages), 2)
            state1 = Ledger.load(state_dir / "state.json")
            self.assertEqual(len(state1.alerts), 2)
            kinds_queued = {item.kind for item in state1.alerts.entries()}
            self.assertEqual(kinds_queued, {"F4_orch_terminated", "F5_stalled_2h"})

            # Tick 2: notifier recovers -> retries both pending alerts, marks sent, clears queue
            notifier.ok = True
            notifier.detail = "ok"
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick1 + timedelta(minutes=1),
            )
            self.assertEqual(len(world.send_calls), 1)
            retry_events = [a for a in r2.actions if a["event"] == "david_retry_sent"]
            self.assertEqual(len(retry_events), 2)
            state2 = Ledger.load(state_dir / "state.json")
            self.assertEqual(len(state2.alerts), 0)
            self.assertEqual(len(state2.marks), 3)
            self.assertTrue(all(mark.status == "sent" for _, mark in state2.marks.items()))

            # Tick 3: already sent -> 0 new messages
            sent_so_far = len(notifier.messages)
            run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick1 + timedelta(minutes=2),
            )
            self.assertEqual(len(notifier.messages), sent_so_far)

    def test_cli_contract_error_fail_closed_and_deduped_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t1 = _utc(2026, 11, 22, 10, 0, 0)
            world = FakeAoWorld(contract_error_on="session_ls", ao_version="0.15.0")
            notifier = FakeNotifier()

            r1 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t1,
            )
            self.assertEqual(r1.status, "cli_contract_error")
            self.assertEqual(r1.ao_version, "0.15.0")
            self.assertEqual(len(world.send_calls), 0)
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("0.15.0", notifier.messages[0])

            # Second tick with same CLI drift -> 0 additional Telegram alerts
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t1 + timedelta(minutes=1),
            )
            self.assertEqual(r2.status, "cli_contract_error")
            self.assertEqual(len(world.send_calls), 0)
            self.assertEqual(len(notifier.messages), 1)

            # CLI returns EXIT_CLI_CONTRACT_ERROR
            buf = io.StringIO()
            rc = main(
                ["tick", "--state-dir", str(state_dir), "--machine", "mac-test"],
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                stdout=buf,
            )
            self.assertEqual(rc, EXIT_CLI_CONTRACT_ERROR)

    def test_daemon_offline_is_silent_exit_zero_with_zero_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(daemon_offline=True)
            notifier = FakeNotifier()

            buf = io.StringIO()
            rc = main(
                ["tick", "--state-dir", str(state_dir), "--machine", "mac-test"],
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                stdout=buf,
            )
            self.assertEqual(rc, EXIT_OK)
            self.assertEqual(buf.getvalue(), "")
            self.assertEqual(len(notifier.messages), 0)
            self.assertEqual(len(world.send_calls), 0)

            # --json still emits valid structured JSON and exit 0
            buf_json = io.StringIO()
            rc_json = main(
                ["tick", "--json", "--state-dir", str(state_dir), "--machine", "mac-test"],
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                stdout=buf_json,
            )
            self.assertEqual(rc_json, EXIT_OK)
            payload = json.loads(buf_json.getvalue())
            self.assertEqual(payload["status"], "daemon_offline")
            self.assertEqual(len(notifier.messages), 0)

    def test_the_tick_is_busy_while_a_holder_has_the_os_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld()
            notifier = FakeNotifier()

            with OsLock(state_dir / "timbre.tick.lock") as held:
                self.assertTrue(held.acquired)
                report = run_tick(
                    state_dir=state_dir,
                    machine="mac-test",
                    runner=world,
                    notifier=notifier,
                    ao_bin="ao",
                )
                self.assertEqual(report.status, "busy")
                self.assertEqual(world.all_calls, [])

    def test_corrupt_state_and_silence_files_raise_state_corruption_error(self) -> None:
        from timbre.store import StateCorruptionError

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            state_path = state_dir / "state.json"
            silence_path = state_dir / "silence.json"

            # Missing files still return empty defaults
            self.assertEqual(Ledger.load(state_path).to_dict(), Ledger().to_dict())
            self.assertEqual(SilenceStore.load(silence_path), SilenceStore())

            # Truncated JSON in state.json -> StateCorruptionError
            state_path.write_text("{truncated", encoding="utf-8")
            with self.assertRaises(StateCorruptionError) as ctx_state:
                Ledger.load(state_path)
            self.assertEqual(ctx_state.exception.path, state_path)

            # Trailing-comma JSON in silence.json -> StateCorruptionError
            silence_path.write_text(
                '{"version": 1, "entries": {"proj-a": {"reason": "manual",}}}',
                encoding="utf-8",
            )
            with self.assertRaises(StateCorruptionError) as ctx_sil_comma:
                SilenceStore.load(silence_path)
            self.assertEqual(ctx_sil_comma.exception.path, silence_path)

            # Non-mapping JSON array in silence.json -> StateCorruptionError
            silence_path.write_text("[]", encoding="utf-8")
            with self.assertRaises(StateCorruptionError) as ctx_sil_arr:
                SilenceStore.load(silence_path)
            self.assertEqual(ctx_sil_arr.exception.path, silence_path)

    def test_dry_run_and_only_project_filter_do_not_send_or_mutate_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            t_worker = _utc(2026, 11, 22, 10, 2, 0)
            t_tick = _utc(2026, 11, 22, 10, 5, 0)

            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": None}, {"id": "proj-b", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t_orch,
                    ),
                    _make_ao_session_json(
                        session_id="w-a",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_worker,
                    ),
                    _make_ao_session_json(
                        session_id="orch-b",
                        project_id="proj-b",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t_orch,
                    ),
                    _make_ao_session_json(
                        session_id="w-b",
                        project_id="proj-b",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_worker,
                    ),
                ],
            )
            notifier = FakeNotifier()

            report = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                config=TickConfig(only_projects=frozenset({"proj-a"}), dry_run=True),
                now=lambda: t_tick,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(report.hechos_count, 1)
            self.assertEqual(len(world.send_calls), 0)
            self.assertEqual(report.actions[0]["event"], "dry_run_ao_send")
            self.assertEqual(report.actions[0]["project_id"], "proj-a")
            self.assertFalse((state_dir / "state.json").exists())
            self.assertFalse((state_dir / "last_foto.json").exists())


if __name__ == "__main__":
    unittest.main()
