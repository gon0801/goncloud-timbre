"""CI facts share one notice with the worker idle fact, and keep their keys and cids."""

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
    def test_f2_ci_done_preserved_on_defer_transient_gh_and_only_project(self) -> None:
        t0 = _utc(2026, 11, 22, 10, 0, 0)
        sha = "abcdef1234567890"

        def pr_payload(num: int, status: str, conclusion: str, updated_at: datetime) -> dict[str, Any]:
            return {
                "number": num,
                "state": "OPEN",
                "headRefOid": sha,
                "updatedAt": format_utc_timestamp(updated_at),
                "statusCheckRollup": [
                    {
                        "__typename": "CheckRun",
                        "name": "ci",
                        "status": status,
                        "conclusion": conclusion,
                    }
                ],
            }

        # Subcase A: deferred_active preserves F2_ci_done until orchestrator is idle
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": "git@github.com:gon0801/repo-a.git"}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0,
                        pr_numbers=[10],
                    )
                ],
                prs_by_repo={"gon0801/repo-a": [pr_payload(10, "IN_PROGRESS", "", t0)]},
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

            # Tick 2: CI failing while orchestrator is active -> deferred_active
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-a",
                project_id="proj-a",
                role="orchestrator",
                activity="active",
                last_activity_at=t0 + timedelta(minutes=1),
                pr_numbers=[10],
            )
            world.prs_by_repo["gon0801/repo-a"] = [
                pr_payload(10, "COMPLETED", "FAILURE", t0 + timedelta(minutes=1))
            ]
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0 + timedelta(minutes=1),
            )
            self.assertEqual([a["event"] for a in r2.actions], ["deferred_active"])
            self.assertEqual(len(world.send_calls), 0)

            # Tick 3: orchestrator becomes idle -> F2_ci_done fires and sends 1 ao send
            world.sessions[0] = _make_ao_session_json(
                session_id="orch-a",
                project_id="proj-a",
                role="orchestrator",
                activity="idle",
                last_activity_at=t0 + timedelta(minutes=1),
                pr_numbers=[10],
            )
            r3 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0 + timedelta(minutes=2),
            )
            self.assertEqual([a["event"] for a in r3.actions], ["sent"])
            self.assertEqual(r3.actions[0]["kind"], "F2_ci_done")
            self.assertEqual(len(world.send_calls), 1)

        # Subcase B (Review Focus #4): partial gh error keeps failed repo snapshot while updating healthy repo
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[
                    {"id": "proj-a", "repo": "git@github.com:gon0801/repo-a.git"},
                    {"id": "proj-b", "repo": "git@github.com:gon0801/repo-b.git"},
                ],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0,
                        pr_numbers=[10],
                    ),
                    _make_ao_session_json(
                        session_id="orch-b",
                        project_id="proj-b",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0,
                        pr_numbers=[20],
                    ),
                ],
                prs_by_repo={
                    "gon0801/repo-a": [pr_payload(10, "IN_PROGRESS", "", t0)],
                    "gon0801/repo-b": [pr_payload(20, "IN_PROGRESS", "", t0)],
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

            # Tick 2: repo-a passes, repo-b times out
            world.prs_by_repo["gon0801/repo-a"] = [
                pr_payload(10, "COMPLETED", "SUCCESS", t0 + timedelta(minutes=1))
            ]
            world.gh_errors_by_repo["gon0801/repo-b"] = CmdResult(
                124, "", "command timed out after 15s"
            )
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0 + timedelta(minutes=1),
            )
            self.assertEqual(
                [(a["project_id"], a["kind"], a["event"]) for a in r2.actions],
                [("proj-a", "F2_ci_done", "sent")],
            )
            saved_tick2 = Ledger.load(state_dir / "state.json")
            self.assertEqual(saved_tick2.baseline.pr_ci[("proj-b", 20)], "pending")
            self.assertEqual(saved_tick2.baseline.pr_ci[("proj-a", 10)], "passing")

            # Tick 3: repo-b recovers as passing -> proj-b alerted, proj-a NOT re-alerted
            world.gh_errors_by_repo.clear()
            world.prs_by_repo["gon0801/repo-b"] = [
                pr_payload(20, "COMPLETED", "SUCCESS", t0 + timedelta(minutes=2))
            ]
            r3 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0 + timedelta(minutes=2),
            )
            self.assertEqual(
                [(a["project_id"], a["kind"], a["event"]) for a in r3.actions],
                [("proj-b", "F2_ci_done", "sent")],
            )

        # Subcase C: --only-project proj-a isolates proj-b retries, wake checks, and last_foto
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[
                    {"id": "proj-a", "repo": "git@github.com:gon0801/repo-a.git"},
                    {"id": "proj-b", "repo": "git@github.com:gon0801/repo-b.git"},
                ],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0,
                        pr_numbers=[10],
                    ),
                    _make_ao_session_json(
                        session_id="orch-b",
                        project_id="proj-b",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0,
                        pr_numbers=[20],
                    ),
                ],
                prs_by_repo={
                    "gon0801/repo-a": [],
                    "gon0801/repo-b": [pr_payload(30, "IN_PROGRESS", "", t0)],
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

            # Seed proj-b pending David retry + last_alert_check + unanswered_streak=1
            st = Ledger.load(state_dir / "state.json")
            st.alerts.push(
                QueuedAlert(
                    fact_key="f4:proj-b:old",
                    text="[TIMBRE] pending for proj-b",
                    queued_at=t0,
                    kind="F4_orch_terminated",
                    project_id="proj-b",
                )
            )
            st.attention.note_sent(
                "proj-b",
                WakeCheck(orch_id="orch-b", fact_key="f1:proj-b:old", sent_at=t0),
            )
            st.save(state_dir / "state.json")

            # Tick 2 with --only-project proj-a while orch-b wakes and proj-b CI finishes
            world.sessions[1] = _make_ao_session_json(
                session_id="orch-b",
                project_id="proj-b",
                role="orchestrator",
                activity="idle",
                last_activity_at=t0 + timedelta(minutes=1),
                pr_numbers=[30],
            )
            world.prs_by_repo["gon0801/repo-b"] = [
                pr_payload(30, "COMPLETED", "SUCCESS", t0 + timedelta(minutes=1))
            ]
            notifier_c = FakeNotifier()
            r2 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier_c,
                ao_bin="ao",
                gh_bin="gh",
                config=TickConfig(only_projects=frozenset({"proj-a"})),
                now=lambda: t0 + timedelta(minutes=1),
            )
            self.assertEqual(r2.actions, ())
            self.assertEqual(notifier_c.messages, [])
            st_mid = Ledger.load(state_dir / "state.json")
            self.assertEqual(len(st_mid.alerts), 1)
            self.assertEqual(st_mid.attention.streak("proj-b"), 1)
            self.assertTrue(st_mid.attention.waiting("proj-b"))

            # Tick 3 (unfiltered): proj-b retry sends, wake_confirmed fires, and F2_ci_done dispatches
            r3 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier_c,
                ao_bin="ao",
                gh_bin="gh",
                now=lambda: t0 + timedelta(minutes=2),
            )
            events_r3 = [a["event"] for a in r3.actions]
            self.assertIn("david_retry_sent", events_r3)
            self.assertIn("wake_confirmed", events_r3)
            self.assertIn("sent", events_r3)
            self.assertEqual(len(notifier_c.messages), 1)
            self.assertEqual(len(world.send_calls), 1)

    def test_f2_ci_done_held_until_the_worker_is_quiet(self) -> None:
        from timbre.store import load_last_foto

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

        def worker(activity: str, last_activity_at: datetime) -> dict[str, Any]:
            return _make_ao_session_json(
                session_id="w-a",
                project_id="proj-a",
                role="worker",
                status="pr_open",
                activity=activity,
                last_activity_at=last_activity_at,
                pr_numbers=[10],
            )

        def orchestrator(last_activity_at: datetime) -> dict[str, Any]:
            return _make_ao_session_json(
                session_id="orch-a",
                project_id="proj-a",
                role="orchestrator",
                activity="idle",
                last_activity_at=last_activity_at,
            )

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": f"git@github.com:{repo}.git"}],
                sessions=[
                    orchestrator(t0 - timedelta(minutes=5)),
                    worker("active", t0),
                ],
                prs_by_repo={
                    repo: [_pr_payload(10, head, status="IN_PROGRESS", conclusion="", updated_at=t0)]
                },
            )
            tick(world, state_dir, t0)

            # CI finishes while the worker is still pushing: held, nothing sent
            world.prs_by_repo[repo] = [
                _pr_payload(
                    10,
                    head,
                    status="COMPLETED",
                    conclusion="SUCCESS",
                    updated_at=t0 + timedelta(minutes=1),
                )
            ]
            r2 = tick(world, state_dir, t0 + timedelta(minutes=1))
            self.assertEqual([a["event"] for a in r2.actions], ["held_ci_done"])
            self.assertEqual(r2.actions[0]["pr"], 10)
            self.assertEqual(world.send_calls, [])
            kept = Ledger.load(state_dir / "state.json")
            self.assertEqual(kept.baseline.pr_ci[( "proj-a", 10)], "pending")

            # The worker settles two minutes after its last activity: one notice, on its head
            world.sessions[1] = worker("idle", t0 + timedelta(minutes=1))
            world.sessions[0] = orchestrator(t0 + timedelta(minutes=2))
            r3 = tick(world, state_dir, t0 + timedelta(minutes=3))
            self.assertEqual(
                [(a["kind"], a["event"]) for a in r3.actions], [("F2_ci_done", "sent")]
            )
            self.assertEqual(len(world.send_calls), 1)
            self.assertIn("PR #10", " ".join(world.send_calls[0]))

            r4 = tick(world, state_dir, t0 + timedelta(minutes=4))
            self.assertEqual(r4.actions, ())
            self.assertEqual(len(world.send_calls), 1)

    def test_f2_ci_done_discards_a_head_the_worker_replaced(self) -> None:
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

        def sessions(activity: str, last_activity_at: datetime, orch_at: datetime) -> list[dict[str, Any]]:
            return [
                _make_ao_session_json(
                    session_id="orch-a",
                    project_id="proj-a",
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=orch_at,
                ),
                _make_ao_session_json(
                    session_id="w-a",
                    project_id="proj-a",
                    role="worker",
                    status="pr_open",
                    activity=activity,
                    last_activity_at=last_activity_at,
                    pr_numbers=[10],
                ),
            ]

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                projects=[{"id": "proj-a", "repo": f"git@github.com:{repo}.git"}],
                sessions=sessions("active", t0, t0 - timedelta(minutes=5)),
                prs_by_repo={
                    repo: [
                        _pr_payload(
                            10, first_head, status="IN_PROGRESS", conclusion="", updated_at=t0
                        )
                    ]
                },
            )
            tick(world, state_dir, t0)

            # CI on the first head finishes while the worker keeps working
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

            # A new head replaces it before the notice could sound
            world.prs_by_repo[repo] = [
                _pr_payload(
                    10,
                    second_head,
                    status="IN_PROGRESS",
                    conclusion="",
                    updated_at=t0 + timedelta(minutes=2),
                )
            ]
            world.sessions = sessions("active", t0 + timedelta(minutes=2), t0 + timedelta(minutes=5))
            r3 = tick(world, state_dir, t0 + timedelta(minutes=2))
            self.assertEqual(r3.actions, ())
            dropped = Ledger.load(state_dir / "state.json")
            self.assertEqual(dropped.baseline.pr_ci[( "proj-a", 10)], "pending")

            # CI on the second head finishes, still held, then the worker settles
            world.prs_by_repo[repo] = [
                _pr_payload(
                    10,
                    second_head,
                    status="COMPLETED",
                    conclusion="SUCCESS",
                    updated_at=t0 + timedelta(minutes=4),
                )
            ]
            r4 = tick(world, state_dir, t0 + timedelta(minutes=4))
            self.assertEqual([a["event"] for a in r4.actions], ["held_ci_done"])
            self.assertEqual(world.send_calls, [])

            world.sessions = sessions("idle", t0 + timedelta(minutes=2), t0 + timedelta(minutes=5))
            r5 = tick(world, state_dir, t0 + timedelta(minutes=6))
            self.assertEqual(
                [(a["kind"], a["event"]) for a in r5.actions], [("F2_ci_done", "sent")]
            )
            self.assertEqual(len(world.send_calls), 1)
            message = " ".join(world.send_calls[0])
            self.assertIn(second_head[:8], message)
            self.assertNotIn(first_head[:8], message)

    def test_f1_and_f2_ci_done_share_one_notice(self) -> None:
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
            )
            tick(world, state_dir, t0)

            # The worker settles and its CI finishes in the same tick: one notice, both facts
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
            r2 = tick(world, state_dir, t0 + timedelta(seconds=150))
            self.assertEqual(len(world.send_calls), 1)
            self.assertEqual(
                [(a["kind"], a["event"]) for a in r2.actions],
                [("F1_worker_idle+F2_ci_done", "sent")],
            )
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F1_worker_idle+F2_ci_done (proj-a)"))
            self.assertIn("w-a", message)
            self.assertIn("PR #10", message)
            self.assertIn("ao session get w-a --transcript 20", message)

            r3 = tick(world, state_dir, t0 + timedelta(seconds=180))
            self.assertEqual(r3.actions, ())
            self.assertEqual(len(world.send_calls), 1)

    def test_f1_and_ci_done_share_one_notice_with_production_ids(self) -> None:
        t0 = _utc(2026, 11, 23, 19, 36, 16)
        head = "d9281fe0a1b2c3d4"
        repo = "gon0801/goncloud-timbre"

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
                projects=[{"id": "goncloud-orbit", "repo": f"git@github.com:{repo}.git"}],
                sessions=[
                    _make_ao_session_json(
                        session_id="goncloud-orbit-32",
                        project_id="goncloud-orbit",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0 - timedelta(minutes=1),
                    ),
                    _make_ao_session_json(
                        session_id="goncloud-orbit-34",
                        project_id="goncloud-orbit",
                        role="worker",
                        status="pr_open",
                        activity="active",
                        last_activity_at=t0,
                        pr_numbers=[746],
                    ),
                ],
                prs_by_repo={
                    repo: [
                        _pr_payload(
                            746, head, status="IN_PROGRESS", conclusion="", updated_at=t0
                        )
                    ]
                },
            )
            tick(world, state_dir, t0)

            # The worker settles and its CI finishes in the same tick, 1000 s later
            world.sessions[1] = _make_ao_session_json(
                session_id="goncloud-orbit-34",
                project_id="goncloud-orbit",
                role="worker",
                status="pr_open",
                activity="idle",
                last_activity_at=t0,
                pr_numbers=[746],
            )
            world.prs_by_repo[repo] = [
                _pr_payload(
                    746,
                    head,
                    status="COMPLETED",
                    conclusion="SUCCESS",
                    updated_at=t0 + timedelta(seconds=1000),
                )
            ]
            r2 = tick(world, state_dir, t0 + timedelta(seconds=1000))
            self.assertEqual(
                [(a["kind"], a["event"]) for a in r2.actions],
                [("F1_worker_idle+F2_ci_done", "sent")],
            )
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertLessEqual(len(message), 400)
            self.assertIn("ao session get goncloud-orbit-34 --transcript 20", message)
            self.assertIn("PR #746", message)

    def test_f1_with_three_ci_done_keeps_its_keys_and_cids_under_the_cap(self) -> None:
        """The longest grouped notice: F1 and three F2b of one worker, production ids.

        It splits by the 400-character cap, every message fits whole, and the keys and
        client_message_ids are the ones the English texts produced (PR-ES): this test
        passes unchanged on the commit before the Spanish summaries.
        """
        t0 = _utc(2026, 11, 23, 19, 36, 16)
        repo = "gon0801/goncloud-timbre"
        heads = {746: "d9281fe0a1b2c3d4", 747: "e1f2a3b4c5d6e7f8", 748: "0a1b2c3d4e5f6a7b"}
        outcome = {746: "SUCCESS", 747: "FAILURE", 748: "SUCCESS"}

        def worker(activity: str) -> dict[str, Any]:
            return _make_ao_session_json(
                session_id="goncloud-orbit-34",
                project_id="goncloud-orbit",
                role="worker",
                status="pr_open",
                activity=activity,
                last_activity_at=t0,
                pr_numbers=sorted(heads),
            )

        def tick(world: FakeAoWorld, state_dir: Path, at: datetime) -> TickReport:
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
                projects=[{"id": "goncloud-orbit", "repo": f"git@github.com:{repo}.git"}],
                sessions=[
                    _make_ao_session_json(
                        session_id="goncloud-orbit-32",
                        project_id="goncloud-orbit",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t0 - timedelta(minutes=1),
                    ),
                    worker("active"),
                ],
                prs_by_repo={
                    repo: [
                        _pr_payload(n, head, status="IN_PROGRESS", conclusion="", updated_at=t0)
                        for n, head in heads.items()
                    ]
                },
            )
            tick(world, state_dir, t0)

            world.sessions[1] = worker("idle")
            done_at = t0 + timedelta(seconds=1000)
            world.prs_by_repo[repo] = [
                _pr_payload(n, head, status="COMPLETED", conclusion=outcome[n], updated_at=done_at)
                for n, head in heads.items()
            ]
            report = tick(world, state_dir, done_at)

            f1 = f"f1:goncloud-orbit:goncloud-orbit-34:{format_utc_timestamp(t0)}"
            f2b = {
                n: f"f2b:goncloud-orbit:pr{n}:{head}:{'failing' if n == 747 else 'passing'}"
                for n, head in heads.items()
            }
            notice_keys = [f"{f1}|{f2b[746]}", f"{f2b[747]}|{f2b[748]}"]
            self.assertEqual(
                [(a["kind"], a["fact_key"], a["event"]) for a in report.actions],
                [
                    ("F1_worker_idle+F2_ci_done", notice_keys[0], "sent"),
                    ("F2_ci_done", notice_keys[1], "sent"),
                ],
            )
            self.assertEqual(
                [call[call.index("--client-message-id") + 1] for call in world.send_calls],
                [fact_client_message_id(key) for key in notice_keys],
            )
            for call in world.send_calls:
                message = call[call.index("--message") + 1]
                self.assertLessEqual(len(message), 400)
                self.assertFalse(message.endswith("..."))


if __name__ == "__main__":
    unittest.main()
