"""Grouped notices recover once, and a corrupt state or silence file fails closed."""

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
    def test_recovering_a_pending_notice_does_not_mark_a_newer_fact_sent(self) -> None:
        t0 = _utc(2026, 11, 22, 10, 0, 0)
        head = "abcdef1234567890"
        repo = "gon0801/repo-a"

        def tick(world: FakeAoWorld, state_dir: Path, at: datetime):
            return run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: at,
            )

        def refuse_first_message(cmd: list[str]) -> CmdResult:
            if "--recover-only" in cmd:
                return CmdResult(0, "ok", "")
            text = cmd[cmd.index("--message") + 1]
            if "PR #10" in text:
                return CmdResult(0, "ok", "")
            return CmdResult(1, "", "daemon dropped the acknowledgement")

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": f"git@github.com:{repo}.git"}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0 - timedelta(minutes=1),
                    ),
                    _make_ao_session_json(
                        session_id="w-a",
                        project_id="proj-a",
                        role="worker",
                        status="pr_open",
                        activity="idle",
                        last_activity_at=t0,
                        pr_numbers=[10],
                    ),
                ],
                prs_by_repo={
                    repo: [_pr_payload(10, head, status="IN_PROGRESS", conclusion="", updated_at=t0)]
                },
                on_send=refuse_first_message,
            )
            # The F1 notice reaches nothing the timbre could confirm: key stays pending_send
            tick(world, state_dir, t0 + timedelta(seconds=150))
            st = Ledger.load(state_dir / "state.json")
            f1_key = f"f1:proj-a:w-a:{format_utc_timestamp(t0)}"
            self.assertEqual(st.marks.status(f1_key), "pending_send")

            # CI finishes in the next tick: the F2 must still reach the coordinator
            world.prs_by_repo[repo] = [
                _pr_payload(
                    10,
                    head,
                    status="COMPLETED",
                    conclusion="SUCCESS",
                    updated_at=t0 + timedelta(seconds=200),
                )
            ]
            tick(world, state_dir, t0 + timedelta(seconds=210))
            messages = [
                call[call.index("--message") + 1]
                for call in world.send_calls
                if "--message" in call
            ]
            self.assertTrue(any("PR #10" in message for message in messages))
            f2_key = f"f2b:proj-a:pr10:{head}:passing"
            st_after = Ledger.load(state_dir / "state.json")
            self.assertEqual(st_after.marks.status(f1_key), "sent")
            self.assertEqual(st_after.marks.status(f2_key), "sent")

    def test_a_grouped_notice_lost_in_flight_is_recovered_once(self) -> None:
        t0 = _utc(2026, 11, 22, 10, 0, 0)
        head = "abcdef1234567890"
        repo = "gon0801/repo-a"

        def lost_then_accepted(cmd: list[str]) -> CmdResult:
            if "--recover-only" in cmd:
                return CmdResult(0, "ok", "")
            return CmdResult(1, "", "daemon dropped the acknowledgement")

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": f"git@github.com:{repo}.git"}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0 - timedelta(minutes=1),
                    ),
                    _make_ao_session_json(
                        session_id="w-a",
                        project_id="proj-a",
                        role="worker",
                        status="pr_open",
                        activity="active",
                        last_activity_at=t0,
                        pr_numbers=[10],
                    ),
                ],
                prs_by_repo={
                    repo: [_pr_payload(10, head, status="IN_PROGRESS", conclusion="", updated_at=t0)]
                },
                on_send=lost_then_accepted,
            )
            run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0,
            )

            # The worker settles and CI finishes: F1 and F2 leave in one message that is lost
            world.sessions[1] = _make_ao_session_json(
                session_id="w-a",
                project_id="proj-a",
                role="worker",
                status="pr_open",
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
            run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0 + timedelta(seconds=150),
            )
            f1_key = f"f1:proj-a:w-a:{format_utc_timestamp(t0)}"
            f2_key = f"f2b:proj-a:pr10:{head}:passing"
            st = Ledger.load(state_dir / "state.json")
            self.assertEqual(st.marks.status(f1_key), "pending_send")
            self.assertEqual(st.marks.status(f2_key), "pending_send")
            self.assertEqual(
                st.marks.get(f1_key).client_message_id,
                st.marks.get(f2_key).client_message_id,
            )

            # Next tick recovers that one message: no second message, one hourly slot
            world.send_calls.clear()
            run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0 + timedelta(seconds=210),
            )
            self.assertEqual(len(world.send_calls), 1)
            self.assertIn("--recover-only", world.send_calls[0])
            st_after = Ledger.load(state_dir / "state.json")
            self.assertEqual(st_after.marks.status(f1_key), "sent")
            self.assertEqual(st_after.marks.status(f2_key), "sent")

    def test_a_recovered_group_covers_the_facts_missing_from_that_tick(self) -> None:
        t0 = _utc(2026, 11, 22, 10, 0, 0)
        head = "abcdef1234567890"
        repo = "gon0801/repo-a"

        def lost_then_accepted(cmd: list[str]) -> CmdResult:
            if "--recover-only" in cmd:
                return CmdResult(0, "ok", "")
            return CmdResult(1, "", "daemon dropped the acknowledgement")

        def tick(world: FakeAoWorld, state_dir: Path, at: datetime):
            return run_tick(
                state_dir=state_dir,
                machine="mac-test",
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
                        activity="idle",
                        last_activity_at=t0 - timedelta(minutes=1),
                    ),
                    _make_ao_session_json(
                        session_id="w-a",
                        project_id="proj-a",
                        role="worker",
                        status="pr_open",
                        activity="active",
                        last_activity_at=t0,
                        pr_numbers=[10],
                    ),
                ],
                prs_by_repo={
                    repo: [_pr_payload(10, head, status="IN_PROGRESS", conclusion="", updated_at=t0)]
                },
                on_send=lost_then_accepted,
            )
            tick(world, state_dir, t0)

            world.sessions[1] = _make_ao_session_json(
                session_id="w-a",
                project_id="proj-a",
                role="worker",
                status="pr_open",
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
            tick(world, state_dir, t0 + timedelta(seconds=150))

            # CI reruns on the same head, so only F1 is detected when the message is confirmed
            world.prs_by_repo[repo] = [
                _pr_payload(
                    10,
                    head,
                    status="IN_PROGRESS",
                    conclusion="",
                    updated_at=t0 + timedelta(seconds=200),
                )
            ]
            tick(world, state_dir, t0 + timedelta(seconds=210))
            f1_key = f"f1:proj-a:w-a:{format_utc_timestamp(t0)}"
            f2_key = f"f2b:proj-a:pr10:{head}:passing"
            st = Ledger.load(state_dir / "state.json")
            self.assertEqual(st.marks.status(f1_key), "sent")
            self.assertEqual(st.marks.status(f2_key), "sent")

            # The same CI result comes back: it is already covered, so nothing new is sent
            world.prs_by_repo[repo] = [
                _pr_payload(
                    10,
                    head,
                    status="COMPLETED",
                    conclusion="SUCCESS",
                    updated_at=t0 + timedelta(seconds=260),
                )
            ]
            world.send_calls.clear()
            tick(world, state_dir, t0 + timedelta(seconds=270))
            self.assertEqual(world.send_calls, [])

    def test_a_crowded_notice_splits_instead_of_losing_a_fact(self) -> None:
        t0 = _utc(2026, 11, 22, 10, 0, 0)
        head = "abcdef1234567890"
        repo = "gon0801/repo-a"
        numbers = tuple(range(10, 18))

        def pr_payload(num: int, status: str, conclusion: str, updated_at: datetime) -> dict:
            return _pr_payload(
                num, head, status=status, conclusion=conclusion, updated_at=updated_at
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
                        activity="idle",
                        last_activity_at=t0 - timedelta(minutes=1),
                    ),
                    _make_ao_session_json(
                        session_id="w-a",
                        project_id="proj-a",
                        role="worker",
                        status="pr_open",
                        activity="active",
                        last_activity_at=t0,
                        pr_numbers=list(numbers),
                    ),
                ],
                prs_by_repo={
                    repo: [
                        pr_payload(num, "IN_PROGRESS", "", t0) for num in numbers
                    ]
                },
            )
            run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0,
            )

            world.sessions[1] = _make_ao_session_json(
                session_id="w-a",
                project_id="proj-a",
                role="worker",
                status="pr_open",
                activity="idle",
                last_activity_at=t0,
                pr_numbers=list(numbers),
            )
            world.prs_by_repo[repo] = [
                pr_payload(num, "COMPLETED", "SUCCESS", t0 + timedelta(seconds=150))
                for num in numbers
            ]
            run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0 + timedelta(seconds=150),
            )

            messages = [
                call[call.index("--message") + 1]
                for call in world.send_calls
                if "--message" in call
            ]
            self.assertGreater(len(messages), 1)
            self.assertTrue(all(len(message) <= 400 for message in messages))
            for num in numbers:
                self.assertTrue(any(f"PR #{num}" in message for message in messages))
            st = Ledger.load(state_dir / "state.json")
            for num in numbers:
                self.assertEqual(
                    st.marks.status(f"f2b:proj-a:pr{num}:{head}:passing"), "sent"
                )

    def test_a_replaced_head_that_arrives_done_sounds_on_the_new_head(self) -> None:
        t0 = _utc(2026, 11, 22, 10, 0, 0)
        first_head = "1111111111111111"
        second_head = "2222222222222222"
        repo = "gon0801/repo-a"

        def tick(world: FakeAoWorld, state_dir: Path, at: datetime):
            return run_tick(
                state_dir=state_dir,
                machine="mac-test",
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
                        activity="idle",
                        last_activity_at=t0 - timedelta(minutes=5),
                    ),
                    _make_ao_session_json(
                        session_id="w-a",
                        project_id="proj-a",
                        role="worker",
                        status="pr_open",
                        activity="active",
                        last_activity_at=t0,
                        pr_numbers=[10],
                    ),
                ],
                prs_by_repo={
                    repo: [
                        _pr_payload(
                            10, first_head, status="IN_PROGRESS", conclusion="", updated_at=t0
                        )
                    ]
                },
            )
            tick(world, state_dir, t0)
            world.prs_by_repo[repo] = [
                _pr_payload(
                    10,
                    first_head,
                    status="COMPLETED",
                    conclusion="SUCCESS",
                    updated_at=t0 + timedelta(minutes=1),
                )
            ]
            tick(world, state_dir, t0 + timedelta(minutes=1))

            # The next head appears already green; the worker has been quiet since minute 1
            world.prs_by_repo[repo] = [
                _pr_payload(
                    10,
                    second_head,
                    status="COMPLETED",
                    conclusion="SUCCESS",
                    updated_at=t0 + timedelta(minutes=2),
                )
            ]
            world.sessions[1] = _make_ao_session_json(
                session_id="w-a",
                project_id="proj-a",
                role="worker",
                status="pr_open",
                activity="idle",
                last_activity_at=t0 + timedelta(minutes=1),
                pr_numbers=[10],
            )
            tick(world, state_dir, t0 + timedelta(minutes=3))

            messages = [
                call[call.index("--message") + 1]
                for call in world.send_calls
                if "--message" in call
            ]
            self.assertEqual(len(messages), 1)
            self.assertIn(second_head[:8], messages[0])
            self.assertNotIn(first_head[:8], messages[0])

    def test_corrupt_state_or_silence_fails_closed_without_sending_or_overwriting(self) -> None:
        from timbre.cli import EXIT_STATE_ERROR

        t_orch = _utc(2026, 11, 22, 10, 0, 0)
        t_worker = _utc(2026, 11, 22, 10, 2, 0)
        t_tick = _utc(2026, 11, 22, 10, 5, 0)

        for filename, raw_corrupt in (
            ("silence.json", '{"version": 1, "entries": {"proj-a": {"reason": "x",}}}'),
            ("state.json", "{truncated"),
        ):
            with self.subTest(corrupt_file=filename):
                with tempfile.TemporaryDirectory() as td:
                    state_dir = Path(td)
                    corrupt_path = state_dir / filename
                    corrupt_path.write_text(raw_corrupt, encoding="utf-8")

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

                    rep = run_tick(
                        state_dir=state_dir,
                        machine="mac-test",
                        runner=world,
                        notifier=notifier,
                        ao_bin="ao",
                        now=lambda: t_tick,
                    )
                    self.assertEqual(rep.status, "state_error")
                    self.assertEqual(world.send_calls, [])
                    self.assertEqual(len(notifier.messages), 1)
                    self.assertEqual(corrupt_path.read_text(encoding="utf-8"), raw_corrupt)

                    # CLI tick returns EXIT_STATE_ERROR (5)
                    buf = io.StringIO()
                    rc = main(
                        ["tick", "--state-dir", td, "--machine", "mac-test"],
                        runner=world,
                        notifier=FakeNotifier(),
                        ao_bin="ao",
                        stdout=buf,
                    )
                    self.assertEqual(rc, EXIT_STATE_ERROR)
                    self.assertEqual(EXIT_STATE_ERROR, 5)
                    self.assertEqual(corrupt_path.read_text(encoding="utf-8"), raw_corrupt)

    def test_corrupt_state_telegram_alert_deduped_across_ticks_and_clears_on_recovery(
        self,
    ) -> None:
        t1 = _utc(2026, 11, 22, 10, 0, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            state_path = state_dir / "state.json"
            state_path.write_text("{truncated", encoding="utf-8")

            world = FakeAoWorld()
            notifier = FakeNotifier()

            # Dry-run must neither notify nor create a dedupe marker
            r_dry = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                config=TickConfig(dry_run=True),
                now=lambda: t1,
            )
            self.assertEqual(r_dry.status, "state_error")
            self.assertEqual(len(notifier.messages), 0)
            self.assertEqual(sorted(p.name for p in state_dir.iterdir()), ["state.json"])

            # Tick 1 notifies once
            r1 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t1,
            )
            self.assertEqual(r1.status, "state_error")
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("está dañado", notifier.messages[0])
            self.assertNotIn("Neon", notifier.messages[0])
            self.assertEqual(state_path.read_text(encoding="utf-8"), "{truncated")

            # Tick 2 on identical corrupt file must NOT spam Telegram
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t1 + timedelta(minutes=1),
            )
            self.assertEqual(r2.status, "state_error")
            self.assertEqual(len(notifier.messages), 1)

            # Changed corrupt content sends a new alert
            state_path.write_text("{different-corruption", encoding="utf-8")
            r3 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t1 + timedelta(minutes=2),
            )
            self.assertEqual(r3.status, "state_error")
            self.assertEqual(len(notifier.messages), 2)

            # Repair state.json -> tick succeeds and clears dedupe marker
            _seed_state(state_dir)
            r4 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t1 + timedelta(minutes=3),
            )
            self.assertEqual(r4.status, "ok")

            # If corruption recurs later with the original bytes, David is notified again
            state_path.write_text("{truncated", encoding="utf-8")
            r5 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t1 + timedelta(minutes=4),
            )
            self.assertEqual(r5.status, "state_error")
            self.assertEqual(len(notifier.messages), 3)

    def test_silence_cli_handles_corrupt_files_with_exit_state_error(self) -> None:
        from timbre.cli import EXIT_STATE_ERROR

        # 1. Corrupt silence.json across ls / add / rm (human and JSON)
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sil_path = sdir / "silence.json"
            raw_bad = '{"version": 1, "entries": {"proj-a": {"reason": "x",}}}'
            sil_path.write_text(raw_bad, encoding="utf-8")

            for argv in (
                ["silence", "ls", "--state-dir", td],
                ["silence", "ls", "--state-dir", td, "--json"],
                ["silence", "add", "proj-b", "--state-dir", td],
                ["silence", "add", "proj-b", "--state-dir", td, "--json"],
                ["silence", "rm", "proj-a", "--state-dir", td],
                ["silence", "rm", "proj-a", "--state-dir", td, "--json"],
            ):
                with self.subTest(argv=argv):
                    buf = io.StringIO()
                    rc = main(argv, stdout=buf)
                    self.assertEqual(rc, EXIT_STATE_ERROR)
                    if "--json" in argv:
                        payload = json.loads(buf.getvalue())
                        self.assertEqual(payload["status"], "state_error")
                        self.assertEqual(payload["path"], str(sil_path))
                    else:
                        self.assertIn("state_error", buf.getvalue())
                    self.assertEqual(sil_path.read_text(encoding="utf-8"), raw_bad)

        # 2. Valid silence.json + corrupt state.json on silence rm -> leaves both untouched
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sil = SilenceStore()
            sil.add("proj-a", "manual", _utc(2026, 11, 22, 10, 0, 0))
            sil.save(sdir / "silence.json")
            state_path = sdir / "state.json"
            state_path.write_text("{broken-state", encoding="utf-8")

            buf = io.StringIO()
            rc = main(["silence", "rm", "proj-a", "--state-dir", td, "--json"], stdout=buf)
            self.assertEqual(rc, EXIT_STATE_ERROR)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "state_error")
            self.assertEqual(payload["path"], str(state_path))
            self.assertTrue(SilenceStore.load(sdir / "silence.json").is_silenced("proj-a"))
            self.assertEqual(state_path.read_text(encoding="utf-8"), "{broken-state")


if __name__ == "__main__":
    unittest.main()
