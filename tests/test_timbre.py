"""Behavior tests for Timbre state, ActionGuard, dispatcher, autostart, and CLI."""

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
import time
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
from timbre.dispatch import (
    ActionGuard,
    LockViolationError,
    NotifyResult,
    TickConfig,
    TickReport,
    _build_ssh_telegram_argv,
    fact_client_message_id,
    format_timbre_message,
    run_tick,
)
from timbre.lector import CmdResult
from timbre.models import Hecho, SessionSnapshot, format_utc_timestamp, parse_utc_timestamp
from timbre.state import (
    PidLock,
    QuotaWait,
    SilenceStore,
    TimbreState,
    default_state_dir,
)


def _utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def _f1_summary(session: str, idle_seconds: int) -> str:
    return (
        f"{idle_seconds}s sin actividad. "
        f"Lee el último reporte: ao session get {session} --transcript 20. "
        "Si dejó un lote en segundo plano, pídele vigilarlo dentro del turno y "
        "reportar al acabar (no esperes sin turno). "
        "Si llegan reportes viejos, compáralos con el estado actual."
    )


_REPORTS_SCHEMA = """
CREATE TABLE reports (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL,
    delivery_state TEXT NOT NULL DEFAULT 'pending',
    available_at TIMESTAMP NOT NULL,
    settlement_deadline TIMESTAMP,
    repeat_count INTEGER NOT NULL DEFAULT 1,
    claim_token TEXT NOT NULL DEFAULT '',
    claimed_at TIMESTAMP,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    acknowledged_at TIMESTAMP,
    last_error TEXT NOT NULL DEFAULT '',
    delivery_batch_id TEXT NOT NULL DEFAULT ''
)
"""


def _write_reports_db(
    path: Path,
    rows: list[tuple[str, str, str, str, str, str]],
    *,
    schema: str = _REPORTS_SCHEMA,
) -> None:
    """Create an ao.db-shaped file holding the given reports, as AO stores them."""
    conn = sqlite3.connect(path)
    try:
        if schema:
            conn.execute(schema)
        for report_id, session_id, project_id, state, created_at, delivery_state in rows:
            conn.execute(
                "INSERT INTO reports (id, session_id, project_id, state, note,"
                " created_at, available_at, delivery_state) VALUES (?,?,?,?,?,?,?,?)",
                (
                    report_id,
                    session_id,
                    project_id,
                    state,
                    "nota de prueba",
                    created_at,
                    created_at,
                    delivery_state,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _make_ao_session_json(
    *,
    session_id: str,
    project_id: str,
    role: str,
    activity: str = "idle",
    status: str = "working",
    is_terminated: bool = False,
    last_activity_at: datetime,
    updated_at: datetime | None = None,
    pr_numbers: list[int] | None = None,
) -> dict[str, Any]:
    upd = updated_at or last_activity_at
    return {
        "id": session_id,
        "projectId": project_id,
        "role": role,
        "status": status,
        "activity": activity,
        "isTerminated": is_terminated,
        "lastActivityAt": format_utc_timestamp(last_activity_at),
        "updatedAt": format_utc_timestamp(upd),
        "prs": [{"number": n} for n in (pr_numbers or [])],
    }


def _pr_payload(
    number: int,
    head_sha: str,
    *,
    status: str,
    conclusion: str,
    updated_at: datetime,
) -> dict[str, Any]:
    return {
        "number": number,
        "state": "OPEN",
        "headRefOid": head_sha,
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


class FakeAoWorld:
    """In-memory AO/GH command runner for testing run_tick and CLI without live calls."""

    def __init__(
        self,
        *,
        ao_version: str = "0.14.0",
        daemon_offline: bool = False,
        contract_error_on: str | None = None,
        projects: list[dict[str, Any]] | None = None,
        sessions: list[dict[str, Any]] | None = None,
        reviews_by_session: dict[str, list[dict[str, Any]]] | None = None,
        prs_by_repo: dict[str, list[dict[str, Any]]] | None = None,
        gh_errors_by_repo: dict[str, CmdResult] | None = None,
        send_returncode: int = 0,
        send_stderr: str = "",
        on_send: Any = None,
        turns_by_session: dict[str, list[dict[str, Any]]] | None = None,
        transcripts_by_session: dict[str, dict[str, Any]] | None = None,
        data_dir: str | None = None,
    ) -> None:
        self.ao_version = ao_version
        self.daemon_offline = daemon_offline
        self.contract_error_on = contract_error_on
        self.projects = projects if projects is not None else [{"id": "proj-a", "repo": None}]
        self.sessions = sessions if sessions is not None else []
        self.reviews_by_session = reviews_by_session or {}
        self.prs_by_repo = prs_by_repo or {}
        self.gh_errors_by_repo = gh_errors_by_repo or {}
        self.send_returncode = send_returncode
        self.send_stderr = send_stderr
        self.on_send = on_send
        self.turns_by_session = turns_by_session or {}
        self.transcripts_by_session = transcripts_by_session or {}
        self.data_dir = data_dir
        self.send_calls: list[list[str]] = []
        self.all_calls: list[list[str]] = []

    def __call__(self, cmd: list[str], timeout: float) -> CmdResult:
        self.all_calls.append(list(cmd))
        exe = cmd[0]
        args = cmd[1:]

        if exe.endswith("gh") or exe == "gh":
            repo_idx = args.index("--repo") + 1
            repo = args[repo_idx]
            if repo in self.gh_errors_by_repo:
                return self.gh_errors_by_repo[repo]
            return CmdResult(0, json.dumps(self.prs_by_repo.get(repo, [])), "")

        if args == ["--version"]:
            return CmdResult(0, f"ao version {self.ao_version}\n", "")

        if args == ["status", "--json"]:
            if self.daemon_offline:
                return CmdResult(1, "", "connection refused: daemon is not running")
            if self.contract_error_on == "status":
                return CmdResult(0, "{not valid json", "")
            status: dict[str, Any] = {"state": "ready"}
            if self.data_dir is not None:
                status["dataDir"] = self.data_dir
            return CmdResult(0, json.dumps(status), "")

        if args == ["project", "ls", "--json"]:
            if self.contract_error_on == "project_ls":
                return CmdResult(0, json.dumps({"unexpected": []}), "")
            return CmdResult(
                0,
                json.dumps({"projects": [{"id": p["id"]} for p in self.projects]}),
                "",
            )

        if len(args) >= 3 and args[0] == "project" and args[1] == "get":
            pid = args[2]
            for proj in self.projects:
                if proj["id"] == pid:
                    project: dict[str, Any] = {"id": pid, "repo": proj.get("repo")}
                    if "config" in proj:
                        project["config"] = proj["config"]
                    return CmdResult(0, json.dumps({"project": project}), "")
            return CmdResult(1, "", f"project not found: {pid}")

        if args == ["session", "ls", "-a", "--include-terminated", "--json"]:
            if self.contract_error_on == "session_ls":
                return CmdResult(0, json.dumps({"wrong_key": []}), "")
            return CmdResult(0, json.dumps({"data": self.sessions}), "")

        if len(args) == 8 and args[0] == "session" and args[1] == "get":
            session_id = args[2]
            if session_id in self.transcripts_by_session:
                return CmdResult(
                    0, json.dumps(self.transcripts_by_session[session_id]), ""
                )
            if session_id in self.turns_by_session:
                return CmdResult(
                    0,
                    json.dumps({"transcript": {"turns": self.turns_by_session[session_id]}}),
                    "",
                )
            for session in self.sessions:
                if session.get("id") != session_id:
                    continue
                last_at = session.get("lastActivityAt")
                state = "running" if session.get("activity") == "active" else "completed"
                turn: dict[str, Any] = {
                    "id": f"turn-{session_id}-{last_at}",
                    "state": state,
                    "requestedAt": last_at,
                }
                if state == "completed":
                    turn["completedAt"] = last_at
                return CmdResult(
                    0,
                    json.dumps({"transcript": {"turns": [turn]}}),
                    "",
                )
            return CmdResult(1, "", "this session has no durable transcript")

        if len(args) >= 3 and args[0] == "review" and args[1] == "ls":
            sid = args[2]
            return CmdResult(0, json.dumps({"reviews": self.reviews_by_session.get(sid, [])}), "")

        if args and args[0] == "send":
            self.send_calls.append(list(cmd))
            if self.on_send is not None:
                override = self.on_send(cmd)
                if isinstance(override, CmdResult):
                    return override
            return CmdResult(self.send_returncode, "ok\n" if self.send_returncode == 0 else "", self.send_stderr)

        return CmdResult(1, "", f"unexpected command: {cmd}")


class FakeNotifier:
    def __init__(self, *, ok: bool = True, detail: str = "sent") -> None:
        self.ok = ok
        self.detail = detail
        self.messages: list[str] = []

    def __call__(self, text: str) -> NotifyResult:
        self.messages.append(text)
        return NotifyResult(ok=self.ok, detail=self.detail)


class TestActionGuard(unittest.TestCase):
    def setUp(self) -> None:
        ts = _utc(2026, 11, 22, 10, 0, 0)
        self.sessions = (
            SessionSnapshot(
                id="orch-1",
                project_id="proj-a",
                role="orchestrator",
                status="working",
                activity="idle",
                is_terminated=False,
                last_activity_at=ts,
                updated_at=ts,
                pr_numbers=(),
            ),
            SessionSnapshot(
                id="orch-dead",
                project_id="proj-b",
                role="orchestrator",
                status="exited",
                activity="exited",
                is_terminated=True,
                last_activity_at=ts,
                updated_at=ts,
                pr_numbers=(),
            ),
            SessionSnapshot(
                id="worker-1",
                project_id="proj-a",
                role="worker",
                status="working",
                activity="idle",
                is_terminated=False,
                last_activity_at=ts,
                updated_at=ts,
                pr_numbers=(),
            ),
        )
        self.guard = ActionGuard(self.sessions)

    def test_blocks_forbidden_subcommands(self) -> None:
        for forbidden in ("restore", "kill", "spawn", "merge", "automation", "delete", "exec"):
            with self.subTest(subcommand=forbidden):
                with self.assertRaises(LockViolationError):
                    self.guard.assert_allowed_subcommand(forbidden)
        self.guard.assert_allowed_subcommand("send")

    def test_blocks_worker_and_terminated_orchestrator(self) -> None:
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "worker-1", "[TIMBRE] hi", client_message_id="abc123"
            )
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "orch-dead", "[TIMBRE] hi", client_message_id="abc123"
            )
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "unknown-id", "[TIMBRE] hi", client_message_id="abc123"
            )

    def test_blocks_missing_prefix_and_oversized_message(self) -> None:
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "orch-1", "no prefix here", client_message_id="abc123"
            )
        too_long = "[TIMBRE] " + ("x" * 392)
        self.assertEqual(len(too_long), 401)
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "orch-1", too_long, client_message_id="abc123"
            )
        exact_400 = "[TIMBRE] " + ("x" * 391)
        argv = self.guard.build_ao_send_argv(
            "ao", "orch-1", exact_400, client_message_id="abc123"
        )
        self.assertEqual(
            argv,
            [
                "ao",
                "send",
                "--session",
                "orch-1",
                "--steer",
                "--client-message-id",
                "abc123",
                "--message",
                exact_400,
            ],
        )

    def test_blocks_empty_client_message_id_and_builds_recover_only(self) -> None:
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "orch-1", "[TIMBRE] ok", client_message_id=""
            )
        argv = self.guard.build_ao_send_argv(
            "ao", "orch-1", "", client_message_id="cid-1", recover_only=True
        )
        self.assertEqual(
            argv,
            [
                "ao",
                "send",
                "--session",
                "orch-1",
                "--steer",
                "--client-message-id",
                "cid-1",
                "--recover-only",
            ],
        )

    def test_format_timbre_message_truncates_safely(self) -> None:
        hecho = Hecho(
            kind="F1_worker_idle",
            project_id="proj-a",
            target="orchestrator",
            orchestrator_id="orch-1",
            fact_key="f1:proj-a:w1:2026-11-22T10:00:00Z",
            detected_at=_utc(2026, 11, 22, 10, 5, 0),
            summary="A" * 500,
        )
        msg = format_timbre_message(hecho)
        self.assertTrue(msg.startswith("[TIMBRE] "))
        self.assertLessEqual(len(msg), 400)
        self.assertTrue(msg.endswith("..."))

    def test_f1_notice_carries_the_report_reading_instructions(self) -> None:
        hecho = Hecho(
            kind="F1_worker_idle",
            project_id="goncloud-orbit",
            target="orchestrator",
            orchestrator_id="goncloud-orbit-32",
            fact_key="f1:goncloud-orbit:goncloud-orbit-34:2026-11-23T19:36:16Z",
            detected_at=_utc(2026, 11, 23, 19, 40, 0),
            summary=_f1_summary("goncloud-orbit-34", 226),
            session_id="goncloud-orbit-34",
        )
        msg = format_timbre_message(hecho)
        self.assertLessEqual(len(msg), 400)
        self.assertIn("ao session get goncloud-orbit-34 --transcript 20", msg)
        self.assertIn("lote en segundo plano", msg)
        self.assertIn("reportes viejos", msg)

    def test_f1_notice_stays_within_the_cap_with_a_four_digit_idle(self) -> None:
        hecho = Hecho(
            kind="F1_worker_idle",
            project_id="comparativa-encargos-1g3jgj4r",
            target="orchestrator",
            orchestrator_id="comparativa-encargos-1g3jgj4r-2",
            fact_key="f1:comparativa-encargos-1g3jgj4r:comparativa-encargos-1g3jgj4r-3:x",
            detected_at=_utc(2026, 11, 23, 19, 40, 0),
            summary=_f1_summary("comparativa-encargos-1g3jgj4r-3", 7200),
            session_id="comparativa-encargos-1g3jgj4r-3",
        )
        self.assertLessEqual(len(format_timbre_message(hecho)), 400)

class TestHungTurnFromTheRealStop(unittest.TestCase):
    """2026-11-24: goncloud-orbit-35 stayed `active` with no new entry for 15+ min.

    The fixture is a trimmed, redacted copy of the real `ao session get` payload for
    that session while it hung: one open turn, and the last entry at 00:47:40Z.
    """

    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ao_0153_session_get_20_hung_turn.json"
    TICK_AT = _utc(2026, 11, 24, 0, 58, 0)

    def setUp(self) -> None:
        self.payload = json.loads(self.FIXTURE.read_text(encoding="utf-8"))
        self.session_id = self.payload["session"]["id"]
        self.project_id = self.payload["session"]["projectId"]

    def _world(self, payload: dict[str, Any] | None = None) -> FakeAoWorld:
        return FakeAoWorld(
            projects=[{"id": self.project_id, "repo": None}],
            sessions=[
                _make_ao_session_json(
                    session_id="goncloud-orbit-32",
                    project_id=self.project_id,
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=_utc(2026, 11, 24, 0, 46, 0),
                ),
                _make_ao_session_json(
                    session_id=self.session_id,
                    project_id=self.project_id,
                    role="worker",
                    activity="active",
                    last_activity_at=_utc(2026, 11, 24, 0, 47, 40),
                ),
            ],
            transcripts_by_session={self.session_id: payload or self.payload},
        )

    def test_hung_turn_wakes_the_coordinator_once_with_the_real_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._world()
            notifier = FakeNotifier()

            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: self.TICK_AT,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            sent = world.send_calls[0]
            self.assertIn("--session", sent)
            self.assertEqual(sent[sent.index("--session") + 1], "goncloud-orbit-32")
            message = sent[sent.index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F6_worker_hung"))
            self.assertIn(self.session_id, message)
            self.assertIn("2026-11-24T00:47:40Z", message)
            self.assertIn("sin avance", message)
            self.assertIn("último paso: command: (redacted)", message)
            self.assertIn(f"ao session get {self.session_id} --transcript 60", message)
            self.assertIn("sin cambiar de modelo", message)
            self.assertLessEqual(len(message), 400)
            self.assertEqual(notifier.messages, [])

            # The same stop point must not sound twice: same simulator, so the
            # counter would catch a duplicate send.
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 0, 59, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.send_calls), 1)

    def test_the_notice_sounds_at_the_first_tick_past_the_threshold(self) -> None:
        # The worker's last output was 00:47:40Z. With the automation entry of
        # 00:49:25Z counted as progress, the first sounding tick would be 00:59:25Z.
        for tick_at, expected in (
            (_utc(2026, 11, 24, 0, 57, 39), 0),
            (_utc(2026, 11, 24, 0, 57, 40), 1),
        ):
            with self.subTest(tick_at=tick_at):
                with tempfile.TemporaryDirectory() as td:
                    world = self._world()
                    report = run_tick(
                        state_dir=Path(td),
                        machine="Gon-PC",
                        runner=world,
                        notifier=FakeNotifier(),
                        ao_bin="ao",
                        now=lambda: tick_at,
                    )
                    self.assertEqual(report.status, "ok")
                    self.assertEqual(len(world.send_calls), expected)
                    if expected:
                        message = world.send_calls[0][
                            world.send_calls[0].index("--message") + 1
                        ]
                        self.assertIn("600s sin avance", message)

    def test_a_worker_that_keeps_writing_new_entries_stays_quiet(self) -> None:
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["entries"].append(
            {"kind": "activity", "activityKind": "command", "createdAt": "2026-11-24T00:57:40Z"}
        )
        with tempfile.TemporaryDirectory() as td:
            world = self._world(payload)
            report = run_tick(
                state_dir=Path(td),
                machine="Gon-PC",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: self.TICK_AT,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.send_calls, [])
            self.assertEqual(report.hechos_count, 0)

    def test_hung_notice_fits_the_message_cap_with_the_longest_ids(self) -> None:
        payload = json.loads(json.dumps(self.payload))
        payload["session"]["id"] = "comparativa-encargos-1g3jgj4r-3"
        payload["session"]["projectId"] = "comparativa-encargos-1g3jgj4r"
        for entry in reversed(payload["transcript"]["entries"]):
            if entry.get("role") != "user":
                entry["summary"] = "x" * 200
                break
        with tempfile.TemporaryDirectory() as td:
            world = FakeAoWorld(
                projects=[{"id": "comparativa-encargos-1g3jgj4r", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="comparativa-encargos-1g3jgj4r-1",
                        project_id="comparativa-encargos-1g3jgj4r",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 0, 46, 0),
                    ),
                    _make_ao_session_json(
                        session_id="comparativa-encargos-1g3jgj4r-3",
                        project_id="comparativa-encargos-1g3jgj4r",
                        role="worker",
                        activity="active",
                        last_activity_at=_utc(2026, 11, 24, 0, 47, 40),
                    ),
                ],
                transcripts_by_session={"comparativa-encargos-1g3jgj4r-3": payload},
            )
            report = run_tick(
                state_dir=Path(td),
                machine="Gon-PC",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: self.TICK_AT,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertLessEqual(len(message), 400)
            self.assertNotIn("...", message)
            self.assertIn("sin cambiar de modelo", message)
            self.assertIn("x" * 20, message)

    def _cut_payload(self) -> dict[str, Any]:
        """The real shape right after the cut: turn 1 failed, turn 2 already running."""
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["turns"] = [
            {
                "id": "e37336fe-66cb-46b7-b29a-c080e614b326",
                "state": "failed",
                "requestedAt": "2026-11-24T00:02:00Z",
                "startedAt": "2026-11-24T00:02:08Z",
                "completedAt": "2026-11-24T01:03:06Z",
                "errorMessage": (
                    'ACP session/prompt: {"code":-32603,"message":"provider stopped '
                    'responding: no ACP output for 15m0s; failing the stalled prompt",'
                    '"data":{"providerData":{"ao.promptStalled":true}}}'
                ),
            },
            {
                "id": "4e700320-7745-4392-b7f1-83326fcf5111",
                "state": "running",
                "requestedAt": "2026-11-24T00:49:25Z",
                "startedAt": "2026-11-24T01:03:06Z",
                "completedAt": None,
            },
        ]
        # Entry 104 of the real transcript: the successor's first output, five
        # seconds after the cut. It must not hide the cut from the coordinator.
        payload["transcript"]["entries"].append(
            {
                "kind": "activity",
                "activityKind": "reasoning",
                "summary": "(redacted)",
                "createdAt": "2026-11-24T01:03:11Z",
                "turnId": "4e700320-7745-4392-b7f1-83326fcf5111",
            }
        )
        return payload

    def test_a_cut_turn_wakes_the_coordinator_even_with_the_next_turn_running(self) -> None:
        payload = self._cut_payload()
        with tempfile.TemporaryDirectory() as td:
            world = self._world(payload)
            report = run_tick(
                state_dir=Path(td),
                machine="Gon-PC",
                runner=world,
                notifier=FakeNotifier(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 4, 0),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F7_turn_cut"))
            self.assertIn("por falta de respuesta", message)
            self.assertIn("2026-11-24T01:03:06Z", message)
            self.assertLessEqual(len(message), 400)

    def test_a_cut_seen_while_the_coordinator_was_busy_is_still_delivered(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeNotifier()

            # Tick 1: the coordinator is working, so the notice is deferred.
            busy = self._world(self._cut_payload())
            busy.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="active",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 30),
            )
            first = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=busy,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 4, 0),
            )
            self.assertEqual(first.status, "ok")
            self.assertEqual(busy.send_calls, [])
            self.assertEqual(
                sorted(a["event"] for a in first.actions),
                ["cut_pending", "deferred_active"],
            )

            # Tick 2: the coordinator is free, but AO's window no longer shows the
            # cut turn. The remembered notice still has to arrive.
            later = self._world()
            later.transcripts_by_session[self.session_id] = {
                "session": self.payload["session"],
                "transcript": {
                    "entries": [
                        {"kind": "activity", "activityKind": "command",
                         "createdAt": "2026-11-24T01:04:30Z"}
                    ],
                    "turns": [
                        {
                            "id": "4e700320-7745-4392-b7f1-83326fcf5111",
                            "state": "running",
                            "startedAt": "2026-11-24T01:03:06Z",
                        }
                    ],
                },
            }
            later.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 30),
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 5, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(later.send_calls), 1)
            message = later.send_calls[0][later.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F7_turn_cut"))
            self.assertIn("por falta de respuesta", message)

            # Tick 3: delivered once, never again.
            third = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 6, 0),
            )
            self.assertEqual(third.status, "ok")
            self.assertEqual(len(later.send_calls), 1)
            state = TimbreState.load(state_dir / "state.json")
            self.assertEqual(state.pending_cuts, {})

    def _window_without_the_cut(self, latest_entry: str = "2026-11-24T01:04:30Z") -> dict[str, Any]:
        return {
            "session": self.payload["session"],
            "transcript": {
                "entries": [
                    {
                        "kind": "activity",
                        "activityKind": "command",
                        "createdAt": latest_entry,
                    }
                ],
                "turns": [
                    {
                        "id": "4e700320-7745-4392-b7f1-83326fcf5111",
                        "state": "running",
                        "startedAt": "2026-11-24T01:03:06Z",
                    }
                ],
            },
        }

    def _busy_tick(self, state_dir: Path, notifier: FakeNotifier, at: datetime) -> None:
        busy = self._world(self._cut_payload())
        busy.sessions[0] = _make_ao_session_json(
            session_id="goncloud-orbit-32",
            project_id=self.project_id,
            role="orchestrator",
            activity="active",
            last_activity_at=_utc(2026, 11, 24, 1, 3, 30),
        )
        report = run_tick(
            state_dir=state_dir,
            machine="Gon-PC",
            runner=busy,
            notifier=notifier,
            ao_bin="ao",
            now=lambda: at,
        )
        self.assertEqual(report.status, "ok")
        self.assertEqual(busy.send_calls, [])

    def test_a_remembered_cut_expires_with_the_cut_not_with_the_reading(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeNotifier()
            # First seen 14 min 53 s after the cut: still worth telling.
            self._busy_tick(state_dir, notifier, _utc(2026, 11, 24, 1, 17, 59))
            world = self._world()
            world.transcripts_by_session[self.session_id] = self._window_without_the_cut(
                "2026-11-24T01:18:00Z"
            )
            late = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 18, 30),
            )
            self.assertEqual(late.status, "ok")
            self.assertEqual(world.send_calls, [])
            self.assertIn("cut_expired", [a["event"] for a in late.actions])
            state = TimbreState.load(state_dir / "state.json")
            self.assertEqual(state.pending_cuts, {})

    def test_a_remembered_cut_goes_to_the_orchestrator_that_is_alive_now(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeNotifier()
            self._busy_tick(state_dir, notifier, _utc(2026, 11, 24, 1, 4, 0))

            world = self._world()
            world.transcripts_by_session[self.session_id] = self._window_without_the_cut()
            world.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                status="exited",
                is_terminated=True,
                last_activity_at=_utc(2026, 11, 24, 1, 4, 0),
            )
            world.sessions.append(
                _make_ao_session_json(
                    session_id="goncloud-orbit-40",
                    project_id=self.project_id,
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=_utc(2026, 11, 24, 1, 4, 40),
                )
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 5, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            sent = world.send_calls[0]
            self.assertEqual(sent[sent.index("--session") + 1], "goncloud-orbit-40")

    def test_a_remembered_cut_replaces_that_sessions_f1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeNotifier()
            self._busy_tick(state_dir, notifier, _utc(2026, 11, 24, 1, 4, 0))

            world = self._world()
            world.transcripts_by_session[self.session_id] = self._window_without_the_cut()
            # The worker now looks idle, so F1 would fire for the same stop.
            world.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 30),
            )
            world.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 0),
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 7, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F7_turn_cut"))
            events = [a["event"] for a in second.actions]
            self.assertIn("f1_replaced_by_cut", events)

            # The replaced F1 must not come back once the cut is gone.
            third = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 8, 0),
            )
            self.assertEqual(third.status, "ok")
            self.assertEqual(len(world.send_calls), 1)

    def test_a_directly_delivered_cut_covers_the_idle_spell_it_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeNotifier()
            # Tick 1 delivers the cut, and the worker is idle by then.
            world = self._world(self._cut_payload())
            world.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 6),
            )
            first = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 4, 0),
            )
            self.assertEqual(first.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            state = TimbreState.load(state_dir / "state.json")
            self.assertEqual(
                state.covered_idle[self.session_id], "2026-11-24T01:03:06Z"
            )

            # Tick 2: AO no longer shows the cut and the worker still looks idle for
            # the same spell. No second notice for the same episode.
            later = self._world()
            later.transcripts_by_session[self.session_id] = self._window_without_the_cut(
                "2026-11-24T01:05:00Z"
            )
            later.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 6),
            )
            later.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 0),
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 6, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(later.send_calls, [])
            events = [a["event"] for a in second.actions]
            self.assertIn("f1_covered_by_cut", events)

    def test_a_cut_that_never_arrives_leaves_the_f1_free_to_sound(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeNotifier()
            # The coordinator is busy, so the cut is only remembered.
            self._busy_tick(state_dir, notifier, _utc(2026, 11, 24, 1, 17, 59))

            # Still busy, and now the worker looks idle for the cut's own spell: the
            # replayed cut displaces that F1 while it waits.
            idle_worker = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 15, 0),
            )
            busy = self._world(self._window_without_the_cut("2026-11-24T01:15:30Z"))
            busy.sessions[1] = idle_worker
            busy.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="active",
                last_activity_at=_utc(2026, 11, 24, 1, 14, 0),
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=busy,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 18, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertIn("f1_replaced_by_cut", [a["event"] for a in second.actions])

            # The cut expires before delivery; that same F1 has to sound now.
            world = self._world()
            world.transcripts_by_session[self.session_id] = self._window_without_the_cut(
                "2026-11-24T01:19:00Z"
            )
            world.sessions[1] = idle_worker
            world.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 14, 0),
            )
            later = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 20, 0),
            )
            self.assertEqual(later.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F1_worker_idle"))
            # It is the same idle spell the cut displaced, now reported on its own.
            final_state = TimbreState.load(state_dir / "state.json")
            self.assertIn(
                f"f1:{self.project_id}:{self.session_id}:2026-11-24T01:15:00Z",
                final_state.sent_keys,
            )

    def test_recovering_a_lost_cut_covers_the_spell_it_was_sent_with(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeNotifier()
            responses = [
                CmdResult(1, "", "transient ipc write error"),
                CmdResult(0, "ok", ""),
            ]

            def handle_send(cmd: list[str]) -> CmdResult:
                return responses.pop(0) if responses else CmdResult(0, "ok", "")

            # Tick 1: the cut notice reaches the daemon but the confirmation is lost.
            world = self._world(self._cut_payload())
            world.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 6),
            )
            world.on_send = handle_send
            first = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 4, 0),
            )
            self.assertEqual(first.status, "ok")
            state = TimbreState.load(state_dir / "state.json")
            cut_key = "f7:goncloud-orbit:goncloud-orbit-35:e37336fe-66cb-46b7-b29a-c080e614b326"
            self.assertEqual(state.sent_keys[cut_key]["status"], "pending_send")
            self.assertEqual(
                state.sent_keys[cut_key]["covered_idle"],
                {self.session_id: "2026-11-24T01:03:06Z"},
            )

            # Tick 2: the worker moved on before the confirmation arrived. Recovery
            # must cover the spell the message was sent with, not the new one.
            later = self._world()
            later.transcripts_by_session[self.session_id] = self._window_without_the_cut(
                "2026-11-24T01:05:00Z"
            )
            later.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 30),
            )
            later.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 0),
            )
            later.on_send = handle_send
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 6, 0),
            )
            self.assertEqual(second.status, "ok")
            recovered = TimbreState.load(state_dir / "state.json")
            self.assertEqual(recovered.covered_idle[self.session_id], "2026-11-24T01:03:06Z")

            # The new spell is still free to sound.
            third = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 7, 0),
            )
            self.assertEqual(third.status, "ok")
            sent_messages = [
                call[call.index("--message") + 1] for call in later.send_calls if "--message" in call
            ]
            self.assertTrue(any(m.startswith("[TIMBRE] F1_worker_idle") for m in sent_messages))

    def test_a_quota_failure_does_not_block_a_session_that_resumed(self) -> None:
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["turns"] = [
            {
                "id": "quota-turn",
                "state": "failed",
                "requestedAt": "2026-11-24T00:40:00Z",
                "startedAt": "2026-11-24T00:40:05Z",
                "completedAt": "2026-11-24T00:50:00Z",
                "errorMessage": "provider.quota: usage limit reached for this 5 hour window",
            },
            {
                "id": "resumed-turn",
                "state": "running",
                "requestedAt": "2026-11-24T00:54:00Z",
                "startedAt": "2026-11-24T00:54:00Z",
            },
        ]
        payload["transcript"]["entries"].append(
            {"kind": "activity", "activityKind": "command", "createdAt": "2026-11-24T00:55:00Z"}
        )
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._world(payload)
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 0, 56, 0),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(notifier.messages, [])
            state = TimbreState.load(state_dir / "state.json")
            self.assertEqual(state.quota_wait, {})
            self.assertEqual(world.send_calls, [])


class TestDispatchFlows(unittest.TestCase):
    def test_normal_send_write_ahead_dedupe_and_wake_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            t_worker = _utc(2026, 11, 22, 10, 2, 0)
            t_tick1 = _utc(2026, 11, 22, 10, 5, 0)

            saw_pending_on_disk: list[str] = []

            def inspect_wal(_cmd: list[str]) -> None:
                on_disk = TimbreState.load(state_dir / "state.json")
                fk = f"f1:proj-a:w-1:{format_utc_timestamp(t_worker)}"
                saw_pending_on_disk.append(on_disk.sent_keys.get(fk, {}).get("status", ""))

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

            saved = TimbreState.load(state_dir / "state.json")
            self.assertEqual(saved.sent_keys[expected_fk]["status"], "sent")
            self.assertEqual(saved.unanswered_streak["proj-a"], 1)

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

            saved_after = TimbreState.load(state_dir / "state.json")
            self.assertEqual(saved_after.unanswered_streak["proj-a"], 0)
            self.assertNotIn("proj-a", saved_after.last_alert_check)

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
            pre_state = TimbreState(
                sent_keys={
                    fk: {
                        "status": "pending_send",
                        "updated_at": format_utc_timestamp(t_tick - timedelta(minutes=1)),
                        "client_message_id": cid,
                        "orch_id": "orch-a",
                    }
                }
            )
            pre_state.save(state_dir / "state.json")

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

            after = TimbreState.load(state_dir / "state.json")
            self.assertEqual(after.sent_keys[fk]["status"], "sent")
            self.assertEqual(after.unanswered_streak["proj-a"], 1)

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
            s1 = TimbreState.load(state_dir / "state.json")
            self.assertEqual(s1.hourly_sends.get("proj-a", []), [])
            self.assertEqual(s1.unanswered_streak.get("proj-a", 0), 0)
            self.assertEqual(s1.sent_keys, {})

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

    def test_rate_cap_allows_six_and_pauses_until_rolling_window_clears(self) -> None:
        self.assertEqual(TickConfig().rate_cap_per_hour, 0)
        cap_cfg = TickConfig(rate_cap_per_hour=6)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            base = _utc(2026, 11, 22, 10, 0, 0)
            world = FakeAoWorld()
            notifier = FakeNotifier()

            # 6 distinct facts within 1 hour, orchestrator wakes between each so streak resets
            for idx in range(6):
                t_orch = base + timedelta(minutes=idx * 8)
                t_worker = t_orch + timedelta(minutes=1)
                t_tick = t_orch + timedelta(minutes=5)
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
                    config=cap_cfg,
                    now=lambda t=t_tick: t,
                )
                self.assertTrue(any(a["event"] == "sent" for a in rep.actions))

            self.assertEqual(len(world.send_calls), 6)
            self.assertEqual(len(notifier.messages), 0)

            # 7th distinct fact within the same 60-minute window -> must NOT call ao send
            t_orch7 = base + timedelta(minutes=48)
            t_worker7 = t_orch7 + timedelta(minutes=1)
            t_tick7 = t_orch7 + timedelta(minutes=5)
            world.sessions = [
                _make_ao_session_json(
                    session_id="orch-a",
                    project_id="proj-a",
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=t_orch7,
                ),
                _make_ao_session_json(
                    session_id="w-1",
                    project_id="proj-a",
                    role="worker",
                    activity="idle",
                    last_activity_at=t_worker7,
                ),
            ]
            rep7 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                config=cap_cfg,
                now=lambda: t_tick7,
            )
            self.assertEqual(len(world.send_calls), 6)
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("6 de 6 avisos", notifier.messages[0])
            self.assertTrue(
                any(
                    a["event"] == "rate_limited" and a["reason"] == "rate_cap_6_per_hour"
                    for a in rep7.actions
                )
            )

            # Must NOT permanently silence the project in silence.json
            silence = SilenceStore.load(state_dir / "silence.json")
            self.assertFalse(silence.is_silenced("proj-a"))

            # Another tick inside the same 60-minute window stays throttled without duplicate Telegram
            rep7_repeat = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                config=cap_cfg,
                now=lambda: t_tick7 + timedelta(minutes=1),
            )
            self.assertEqual(len(world.send_calls), 6)
            self.assertEqual(len(notifier.messages), 1)
            self.assertTrue(any(a["event"] == "rate_limited" for a in rep7_repeat.actions))

            # Once the oldest send ages past 60m, dispatching resumes automatically
            t_tick_recovered = base + timedelta(minutes=66)
            rep8 = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                config=cap_cfg,
                now=lambda: t_tick_recovered,
            )
            self.assertEqual(len(world.send_calls), 7)
            self.assertTrue(any(a["event"] == "sent" for a in rep8.actions))

    def test_default_has_no_rate_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            base = _utc(2026, 11, 22, 10, 0, 0)
            state = TimbreState(
                hourly_sends={
                    "proj-a": [format_utc_timestamp(base + timedelta(minutes=i)) for i in range(20)]
                }
            )
            state.save(state_dir / "state.json")
            world = FakeAoWorld()
            notifier = FakeNotifier()
            t_orch = base + timedelta(minutes=20)
            t_worker = t_orch + timedelta(minutes=1)
            t_tick = t_orch + timedelta(minutes=5)
            world.sessions = [
                _make_ao_session_json(
                    session_id="orch-a",
                    project_id="proj-a",
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=t_orch,
                ),
                _make_ao_session_json(
                    session_id="w-21",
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
                now=lambda: t_tick,
            )

            self.assertTrue(any(a["event"] == "sent" for a in rep.actions), rep.actions)
            self.assertEqual(len(world.send_calls), 1)
            self.assertEqual(len(notifier.messages), 0)
            self.assertEqual(len(TimbreState.load(state_dir / "state.json").hourly_sends["proj-a"]), 21)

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
            seeded = TimbreState()
            seeded.unanswered_streak["proj-a"] = 2
            seeded.save(state_dir / "state.json")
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
            state1 = TimbreState.load(state_dir / "state.json")
            self.assertEqual(len(state1.pending_david_alerts), 2)
            kinds_queued = {item["kind"] for item in state1.pending_david_alerts}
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
            state2 = TimbreState.load(state_dir / "state.json")
            self.assertEqual(state2.pending_david_alerts, [])
            self.assertEqual(len(state2.sent_keys), 3)
            self.assertTrue(all(v["status"] == "sent" for v in state2.sent_keys.values()))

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

    def test_pid_lock_busy_when_held_and_recovers_dead_pid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            lock_path = state_dir / "timbre.lock"
            world = FakeAoWorld()
            notifier = FakeNotifier()

            with PidLock(lock_path) as held:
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

            # Simulate a crashed process leaving a dead PID in timbre.lock
            lock_path.write_text("99999999\n", encoding="utf-8")
            with PidLock(lock_path, is_pid_alive=lambda pid: False) as recovered:
                self.assertTrue(recovered.acquired)
                self.assertEqual(
                    lock_path.read_text(encoding="utf-8").strip().split(":", 1)[0],
                    str(os.getpid()),
                )
            self.assertFalse(lock_path.exists())

    def test_corrupt_state_and_silence_files_raise_state_corruption_error(self) -> None:
        from timbre.state import StateCorruptionError

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            state_path = state_dir / "state.json"
            silence_path = state_dir / "silence.json"

            # Missing files still return empty defaults
            self.assertEqual(TimbreState.load(state_path), TimbreState())
            self.assertEqual(SilenceStore.load(silence_path), SilenceStore())

            # Truncated JSON in state.json -> StateCorruptionError
            state_path.write_text("{truncated", encoding="utf-8")
            with self.assertRaises(StateCorruptionError) as ctx_state:
                TimbreState.load(state_path)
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

    def test_pidlock_concurrent_stale_recovery_grants_exactly_one_owner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "timbre.lock"
            lock_path.write_text("99999999\n", encoding="utf-8")

            barrier = threading.Barrier(2)
            first_done = threading.Event()
            results: list[bool] = [False, False]
            seen_threads: set[int] = set()
            seen_guard = threading.Lock()
            owners: list[PidLock] = []

            def run_worker(idx: int) -> None:
                def is_alive(pid: int) -> bool:
                    if pid != 99999999:
                        return True
                    with seen_guard:
                        first_call = idx not in seen_threads
                        if first_call:
                            seen_threads.add(idx)
                    if first_call:
                        barrier.wait(timeout=5.0)
                        if idx == 1:
                            first_done.wait(timeout=0.1)
                    return False

                lock = PidLock(lock_path, is_pid_alive=is_alive)
                acquired = lock.acquire()
                results[idx] = acquired
                if idx == 0:
                    first_done.set()
                owners.append(lock)

            t0 = threading.Thread(target=run_worker, args=(0,))
            t1 = threading.Thread(target=run_worker, args=(1,))
            t0.start()
            t1.start()
            t0.join(timeout=5.0)
            t1.join(timeout=5.0)

            try:
                self.assertEqual(sum(results), 1)
            finally:
                for lock in owners:
                    lock.release()

    def test_pidlock_release_never_unlinks_foreign_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "timbre.lock"
            owner1 = PidLock(lock_path)
            self.assertTrue(owner1.acquire())
            lock_path.write_text("54321:foreign\n", encoding="utf-8")

            owner1.release()

            self.assertFalse(owner1.acquired)
            self.assertTrue(lock_path.exists())
            self.assertEqual(lock_path.read_text(encoding="utf-8"), "54321:foreign\n")

    def test_pidlock_recovers_stale_reclaim_mutex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "timbre.lock"
            reclaim_path = Path(td) / "timbre.lock.reclaim"
            lock_path.write_text("99999999\n", encoding="utf-8")
            reclaim_path.write_text("88888:crashed\n", encoding="utf-8")

            # While reclaim mutex is fresh, acquire must back off non-blockingly
            busy_lock = PidLock(
                lock_path,
                reclaim_stale_seconds=60.0,
                is_pid_alive=lambda _p: False,
            )
            self.assertFalse(busy_lock.acquire())
            self.assertTrue(reclaim_path.exists())

            # Backdate reclaim mutex beyond reclaim_stale_seconds -> recovered and cleaned up
            old_ts = time.time() - 5.0
            os.utime(reclaim_path, (old_ts, old_ts))

            lock = PidLock(
                lock_path,
                reclaim_stale_seconds=0.1,
                is_pid_alive=lambda _p: False,
            )
            self.assertTrue(lock.acquire())
            self.assertFalse(reclaim_path.exists())
            lock.release()
            self.assertFalse(lock_path.exists())

    def test_pidlock_concurrent_expired_reclaim_recovery_grants_exactly_one_owner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "timbre.lock"
            reclaim_path = Path(td) / "timbre.lock.reclaim"
            lock_path.write_text("99999999\n", encoding="utf-8")
            reclaim_path.write_text("88888:crashed\n", encoding="utf-8")
            old_ts = time.time() - 60.0
            os.utime(reclaim_path, (old_ts, old_ts))

            barrier = threading.Barrier(2)
            results: list[bool] = [False, False]
            owners: list[PidLock] = []
            call_counts = [0, 0]

            def run_contender(idx: int) -> None:
                def is_alive(pid: int) -> bool:
                    if pid != 99999999:
                        return True
                    call_counts[idx] += 1
                    if call_counts[idx] == 1:
                        barrier.wait(timeout=5.0)
                        if idx == 1:
                            time.sleep(0.02)
                    elif idx == 0 and call_counts[idx] == 2:
                        # Hold the recovery section longer than reclaim_stale_seconds
                        time.sleep(0.05)
                    return False

                lock = PidLock(
                    lock_path,
                    reclaim_stale_seconds=0.01,
                    is_pid_alive=is_alive,
                )
                results[idx] = lock.acquire()
                owners.append(lock)

            t0 = threading.Thread(target=run_contender, args=(0,))
            t1 = threading.Thread(target=run_contender, args=(1,))
            t0.start()
            t1.start()
            t0.join(timeout=5.0)
            t1.join(timeout=5.0)

            try:
                self.assertEqual(sum(results), 1)
                self.assertFalse(reclaim_path.exists())
            finally:
                for lock in owners:
                    lock.release()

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
            self.assertEqual(TimbreState.load(state_dir / "state.json").unanswered_streak["proj-a"], 1)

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
            self.assertEqual(TimbreState.load(state_dir / "state.json").unanswered_streak["proj-a"], 2)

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
            state_after_rm = TimbreState.load(state_dir / "state.json")
            self.assertEqual(state_after_rm.unanswered_streak["proj-a"], 0)
            self.assertNotIn("proj-a", state_after_rm.last_alert_check)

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

    def test_silence_mutations_respect_tick_pidlock_without_overwriting_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_orch = _utc(2026, 11, 22, 10, 0, 0)
            t_worker = _utc(2026, 11, 22, 10, 2, 0)
            t_tick = _utc(2026, 11, 22, 10, 5, 0)

            # Seed silenced project with unanswered_streak == 2
            TimbreState(
                unanswered_streak={"proj-a": 2},
                last_alert_check={
                    "proj-a": {
                        "orch_last_at": format_utc_timestamp(t_orch),
                        "fact_key": "f1:proj-a:w-old",
                        "sent_at": format_utc_timestamp(t_orch),
                        "orch_id": "orch-a",
                    }
                },
            ).save(state_dir / "state.json")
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
                # While tick holds PidLock after loading state, silence rm must return busy without mutating files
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
                    TimbreState.load(state_dir / "state.json").unanswered_streak["proj-a"], 2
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

            # After tick finishes and releases PidLock, silence rm succeeds and resets streak cleanly
            buf_rm_ok = io.StringIO()
            rc_rm_ok = main(
                ["silence", "rm", "proj-a", "--state-dir", td, "--json"],
                stdout=buf_rm_ok,
            )
            self.assertEqual(rc_rm_ok, EXIT_OK)
            self.assertFalse(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))
            state_after = TimbreState.load(state_dir / "state.json")
            self.assertEqual(state_after.unanswered_streak["proj-a"], 0)
            self.assertNotIn("proj-a", state_after.last_alert_check)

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

    def test_exited_orch_deferred_and_recover_only_respects_idle_and_rate_cap(self) -> None:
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
            self.assertEqual(rep.actions[0]["activity"], "exited")
            self.assertEqual(world.send_calls, [])

        # 2. pending_send with active orchestrator -> deferred_active, zero sends
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            TimbreState(
                sent_keys={
                    fk: {
                        "status": "pending_send",
                        "updated_at": format_utc_timestamp(t_tick - timedelta(minutes=1)),
                        "client_message_id": cid,
                        "orch_id": "orch-a",
                    }
                }
            ).save(state_dir / "state.json")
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

        # 3. pending_send with idle orchestrator and 6 sends in last 60m -> escalated_cap
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            six_sends = [
                format_utc_timestamp(t_tick - timedelta(minutes=m))
                for m in (50, 40, 30, 20, 10, 5)
            ]
            TimbreState(
                sent_keys={
                    fk: {
                        "status": "pending_send",
                        "updated_at": format_utc_timestamp(t_tick - timedelta(minutes=1)),
                        "client_message_id": cid,
                        "orch_id": "orch-a",
                    }
                },
                hourly_sends={"proj-a": six_sends},
            ).save(state_dir / "state.json")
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
                config=TickConfig(rate_cap_per_hour=6),
                now=lambda: t_tick,
            )
            self.assertEqual([a["event"] for a in rep.actions], ["rate_limited"])
            self.assertEqual(world.send_calls, [])
            self.assertEqual(len(TimbreState.load(state_dir / "state.json").hourly_sends["proj-a"]), 6)
            self.assertFalse(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-a"))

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
            self.assertEqual(TimbreState.load(state_dir / "state.json").sent_keys[fk]["status"], "pending_send")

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
            self.assertEqual(TimbreState.load(state_dir / "state.json").sent_keys[fk]["status"], "sent")
            # Both recover-only and fallback normal send used the exact same deterministic cid
            self.assertIn(cid, world.send_calls[1])
            self.assertIn("--recover-only", world.send_calls[1])
            self.assertIn(cid, world.send_calls[2])
            self.assertIn("--message", world.send_calls[2])

        # Case 2: 2 consecutive non-"not found" recover errors clear pending_send and retry normal send
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            TimbreState(
                sent_keys={
                    fk: {
                        "status": "pending_send",
                        "updated_at": format_utc_timestamp(t_tick1),
                        "client_message_id": cid,
                        "orch_id": "orch-a",
                    }
                }
            ).save(state_dir / "state.json")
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
                TimbreState.load(state_dir / "state.json").sent_keys[fk]["recover_failures"], 1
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
            self.assertEqual(TimbreState.load(state_dir / "state.json").sent_keys[fk]["status"], "sent")
            self.assertIn(cid, world2.send_calls[-1])
            self.assertIn("--message", world2.send_calls[-1])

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
            from timbre.state import load_last_foto

            saved_tick2 = load_last_foto(state_dir / "last_foto.json")
            self.assertIsNotNone(saved_tick2)
            assert saved_tick2 is not None
            self.assertEqual(saved_tick2.failed_gh_repos, ("gon0801/repo-b",))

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
            st = TimbreState.load(state_dir / "state.json")
            st.pending_david_alerts.append(
                {
                    "fact_key": "f4:proj-b:old",
                    "text": "[TIMBRE] pending for proj-b",
                    "queued_at": format_utc_timestamp(t0),
                    "kind": "F4_orch_terminated",
                    "project_id": "proj-b",
                }
            )
            st.unanswered_streak["proj-b"] = 1
            st.last_alert_check["proj-b"] = {
                "orch_last_at": format_utc_timestamp(t0),
                "fact_key": "f1:proj-b:old",
                "sent_at": format_utc_timestamp(t0),
                "orch_id": "orch-b",
            }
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
            st_mid = TimbreState.load(state_dir / "state.json")
            self.assertEqual(len(st_mid.pending_david_alerts), 1)
            self.assertEqual(st_mid.unanswered_streak["proj-b"], 1)
            self.assertIn("proj-b", st_mid.last_alert_check)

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
        from timbre.state import load_last_foto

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
            kept = load_last_foto(state_dir / "last_foto.json")
            assert kept is not None
            self.assertEqual(
                [(pr.number, pr.head_sha, pr.ci_state) for pr in kept.open_prs],
                [(10, head, "pending")],
            )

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
            from timbre.state import load_last_foto

            dropped = load_last_foto(state_dir / "last_foto.json")
            assert dropped is not None
            self.assertEqual(
                [(pr.number, pr.head_sha, pr.ci_state) for pr in dropped.open_prs],
                [(10, second_head, "pending")],
            )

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
            st = TimbreState.load(state_dir / "state.json")
            f1_key = f"f1:proj-a:w-a:{format_utc_timestamp(t0)}"
            self.assertEqual(st.sent_keys[f1_key]["status"], "pending_send")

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
            st_after = TimbreState.load(state_dir / "state.json")
            self.assertEqual(st_after.sent_keys[f1_key]["status"], "sent")
            self.assertEqual(st_after.sent_keys[f2_key]["status"], "sent")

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
            st = TimbreState.load(state_dir / "state.json")
            self.assertEqual(st.sent_keys[f1_key]["status"], "pending_send")
            self.assertEqual(st.sent_keys[f2_key]["status"], "pending_send")
            self.assertEqual(
                st.sent_keys[f1_key]["client_message_id"],
                st.sent_keys[f2_key]["client_message_id"],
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
            st_after = TimbreState.load(state_dir / "state.json")
            self.assertEqual(st_after.sent_keys[f1_key]["status"], "sent")
            self.assertEqual(st_after.sent_keys[f2_key]["status"], "sent")
            self.assertEqual(len(st_after.hourly_sends["proj-a"]), 1)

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
            st = TimbreState.load(state_dir / "state.json")
            self.assertEqual(st.sent_keys[f1_key]["status"], "sent")
            self.assertEqual(st.sent_keys[f2_key]["status"], "sent")
            self.assertEqual(len(st.hourly_sends["proj-a"]), 1)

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
            self.assertEqual(
                len(TimbreState.load(state_dir / "state.json").hourly_sends["proj-a"]), 1
            )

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
            st = TimbreState.load(state_dir / "state.json")
            for num in numbers:
                self.assertEqual(
                    st.sent_keys[f"f2b:proj-a:pr{num}:{head}:passing"]["status"], "sent"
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
            TimbreState().save(state_path)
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

    def test_is_cid_not_found_does_not_treat_session_not_found_as_missing_cid(self) -> None:
        from timbre.dispatch import _is_cid_not_found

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
            state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(
                state["sent_keys"][
                    "cli_drift:Gon-PC:0.14.0:ao session get <session> --transcript 60 --cap 400 --json"
                ]["status"],
                "sent",
            )
            self.assertEqual(state["unreadable_since"], {"proj-a": "2026-11-23T20:30:00Z"})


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


QUOTA_ERROR_2311 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit reached '
    'for 5 hour. Your limit will reset at 2026-11-23 20:26:24","data":'
    '{"providerData":{"errorName":"provider.quota","service":"session"}}}'
)

# Measured 2026-11-24 08:58:07Z, goncloud-orbit-36. 320 characters: at cap 200 the
# CLI elided the middle, which is where "reset at" lives.
QUOTA_ERROR_2411 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit reached '
    'for 5 hour. Your limit will reset at 2026-11-24 19:04:11","data":'
    '{"ao.persistentEventId":"acp-host:cc614c60d4552173512212859c281d881f56d9dc7d7869'
    '64fbeab0926027fa3a:16873","providerData":{"errorName":"provider.quota",'
    '"service":"session"}}}'
)

# Real text of the turn that failed at 2026-11-24T17:45:37Z in concentrador-71, read
# from Agent Orchestrator before that session was deleted. The workspace id in the
# billing URL is replaced; `provider.quota` arrives exactly like that, which is why
# the label alone used to read this as an exhausted quota with no hour.
BALANCE_ERROR_1745 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Insufficient balance. '
    "This request is pay-as-you-go, billed to OpenCode Models credits. Top up at "
    "https://opencode.ai/console/<workspace>/billing?credits=1. OpenCode Go covers only "
    'requests to the OpenCode Go provider.","data":{"providerData":'
    '{"errorName":"provider.quota","service":"session"}}}'
)


def _turn(
    turn_id: str,
    state: str,
    started: datetime,
    completed: datetime | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    turn: dict[str, Any] = {
        "id": turn_id,
        "state": state,
        "requestedAt": format_utc_timestamp(started),
    }
    if completed is not None:
        turn["completedAt"] = format_utc_timestamp(completed)
    if error is not None:
        turn["errorMessage"] = error
    return turn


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
        return TimbreState.load(self.state_dir / "state.json").quota_wait["proj-a"]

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
        self.assertEqual(TimbreState.load(self.state_dir / "state.json").quota_wait, {})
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
        saved = TimbreState.load(self.state_dir / "state.json")
        self.assertEqual(
            sorted(key for key in saved.sent_keys if key.startswith("qback:")),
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
        self.assertEqual(TimbreState.load(self.state_dir / "state.json").quota_wait, {})

        self.world.sessions.append(orch)
        self.tick(self.at(9, 18))
        self.assertEqual(len(self.notifier.messages), 1)
        self.assertFalse(any("Q_quota_back" in " ".join(call) for call in self.world.send_calls))

    def test_failed_quota_notice_and_due_probe_wait_for_a_live_coordinator(self) -> None:
        orch = self.world.sessions.pop()
        self.notifier.ok = False
        self.worker(
            "worker-a",
            _turn("quota", "failed", self.at(9, 0), self.at(9, 1), "Usage limit reached"),
        )
        self.tick(self.at(9, 2))
        self.assertEqual(len(self.notifier.messages), 1)
        saved = TimbreState.load(self.state_dir / "state.json")
        self.assertEqual([a["kind"] for a in saved.pending_david_alerts], ["quota_wait"])

        self.notifier.ok = True
        self.tick(self.at(9, 17))
        self.assertEqual(len(self.notifier.messages), 1)
        self.assertEqual(self.world.send_calls, [])

        self.world.sessions.append(orch)
        self.tick(self.at(9, 18))
        self.tick(self.at(9, 19))
        self.assertEqual(len(self.notifier.messages), 2)  # One failed attempt, one delivery.
        self.assertEqual(len(self.world.send_calls), 1)
        self.assertIn("Q_quota_back", " ".join(self.world.send_calls[0]))
        self.assertEqual(TimbreState.load(self.state_dir / "state.json").pending_david_alerts, [])

    def test_first_readable_hour_already_expired_triggers_the_first_probe(self) -> None:
        failed_at = self.at(11, 3)
        TimbreState(
            quota_wait={
                "proj-a": QuotaWait(
                    since=failed_at,
                    source_session_id="worker-a",
                    source_turn_id="quota",
                    resume_at=None,
                    next_check=self.at(11, 18),
                    tz_label="sin hora",
                    error_excerpt="Usage limit reached",
                )
            }
        ).save(self.state_dir / "state.json")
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
            saved = TimbreState.load(state_dir / "state.json")
            self.assertEqual(saved.unanswered_streak["proj-a"], 1)
            self.assertNotIn("proj-a", saved.last_alert_check)
            self.assertEqual(saved.quota_wait, {})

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
            saved = TimbreState.load(state_dir / "state.json")
            wait = saved.quota_wait["goncloud-orbit"]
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
            saved_after = TimbreState.load(state_dir / "state.json")
            # Delivery is not recovery: the incident stays open until a healthy turn.
            self.assertIn("goncloud-orbit", saved_after.quota_wait)
            self.assertEqual(saved_after.quota_wait["goncloud-orbit"].probe_seq, 1)
            self.assertEqual(
                saved_after.quota_wait["goncloud-orbit"].next_check,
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
            closed = TimbreState.load(state_dir / "state.json")
            self.assertEqual(closed.quota_wait, {})
            self.assertEqual(
                closed.ignored_failed_turns["goncloud-orbit"], ["turn-quota"]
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
            saved = TimbreState.load(state_dir / "state.json")
            self.assertEqual(
                sorted(saved.quota_wait["proj-shared"].seen_turn_ids),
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
            after = TimbreState.load(state_dir / "state.json")
            self.assertIn("proj-shared", after.quota_wait)
            self.assertEqual(after.quota_wait["proj-shared"].probe_seq, 1)
            self.assertFalse(after.ignored_failed_turns.get("proj-shared"))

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
            self.assertEqual(TimbreState.load(state_dir / "state.json").quota_wait, {})
            self.assertEqual(
                sorted(TimbreState.load(state_dir / "state.json").ignored_failed_turns["proj-shared"]),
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
            state = TimbreState(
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
            state.save(state_dir / "state.json")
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
            saved = TimbreState.load(state_dir / "state.json")
            self.assertEqual(saved.pending_david_alerts, [])
            self.assertEqual(saved.quota_wait["proj-q"].seen_turn_ids, ["turn-new"])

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
            self.assertEqual(TimbreState.load(state_dir / "state.json").quota_wait, {})

    def test_only_project_filter_leaves_other_waits_unfinalized(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            now = _utc(2026, 11, 23, 10, 19, 1)
            state = TimbreState(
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
                        tz_label="sin hora",
                        error_excerpt="quota",
                        seen_turn_ids=["turn-b"],
                    )
                },
            )
            state.save(state_dir / "state.json")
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
            saved = TimbreState.load(state_dir / "state.json")
            self.assertIn("proj-b", saved.quota_wait)
            self.assertEqual(saved.ignored_failed_turns, {})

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
            saved = TimbreState.load(state_dir / "state.json")
            self.assertEqual(
                saved.quota_wait["proj-q"].next_check, t_failed + timedelta(minutes=15)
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
            saved_probe = TimbreState.load(state_dir / "state.json")
            self.assertEqual(saved_probe.quota_wait["proj-q"].probe_seq, 1)
            self.assertEqual(
                saved_probe.quota_wait["proj-q"].next_check,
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
            self.assertEqual(TimbreState.load(state_dir / "state.json").quota_wait, {})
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
            saved = TimbreState.load(state_dir / "state.json")
            self.assertEqual(
                saved.quota_wait["proj-q2"].resume_at, _utc(2026, 11, 23, 13, 2, 0)
            )
            # A new hour updates the wait; the incident still sends one Telegram.
            self.assertEqual(len(notifier.messages), 1)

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
            saved = TimbreState.load(state_dir / "state.json")
            self.assertIn("proj-gone", saved.quota_wait)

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
            self.assertEqual(TimbreState.load(state_dir / "state.json").quota_wait, {})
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
            wait = TimbreState.load(state_dir / "state.json").quota_wait["proj-two"]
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
            wait = TimbreState.load(state_dir / "state.json").quota_wait["proj-spent"]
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
            wait = TimbreState.load(state_dir / "state.json").quota_wait["proj-split"]
            self.assertEqual(wait.since, _utc(2026, 11, 24, 9, 2, 0))
            self.assertIsNone(wait.resume_at)
            self.assertEqual(len(notifier.messages), 1)

    def test_a_wait_from_the_older_reader_adopts_the_hour_now_visible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            failed_at = _utc(2026, 11, 24, 8, 58, 7)
            state = TimbreState(
                quota_wait={
                    "proj-old": QuotaWait(
                        since=failed_at,
                        source_session_id="w-old3",
                        source_turn_id="turn-old3",
                        resume_at=None,
                        next_check=_utc(2026, 11, 24, 9, 13, 7),
                        tz_label="sin hora",
                        error_excerpt="Usage limit reached",
                        seen_turn_ids=["turn-old3"],
                    )
                }
            )
            state.save(state_dir / "state.json")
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
            wait = TimbreState.load(state_dir / "state.json").quota_wait["proj-old"]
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

        state_after = TimbreState.load(state_dir / "state.json")
        self.assertEqual(state_after.quota_wait, {})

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
            final_state = TimbreState.load(state_dir / "state.json")
            self.assertEqual(final_state.quota_wait, {})
            self.assertEqual(
                sorted(final_state.ignored_failed_turns["goncloud-orbit"]),
                ["turn-32-quota", "turn-34-quota"],
            )

            stop_after_return = (sent_at - quota_return).total_seconds()
            self.assertLessEqual(stop_after_return, 180)
            self.assertGreater(stop_after_return, 0)
            # Old behaviour: 12:26:24Z to 14:46:32Z = 2h20m08s.
            self.assertLess(stop_after_return, 2 * 3600 + 20 * 60 + 8)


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

        state_after = TimbreState.load(state_dir / "state.json")
        self.assertEqual(state_after.quota_wait, {})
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
            wait = TimbreState.load(state_dir / "state.json").quota_wait["concentrador"]
            self.assertIsNone(wait.provider)
            self.assertEqual(wait.default_provider, "DeepSeek")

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
            wait = TimbreState.load(state_dir / "state.json").quota_wait["proj-unknown"]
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
            wait = TimbreState.load(state_dir / "state.json").quota_wait["proj-mix"]
            self.assertEqual(wait.kind.value, "balance")
            self.assertIsNone(wait.resume_at)
            self.assertEqual(wait.next_check, _utc(2026, 11, 24, 9, 35, 1))


class TestStateAndCli(unittest.TestCase):
    def test_the_tick_records_the_commit_it_ran(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(projects=[], sessions=[])
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 18, 5, 1),
            )
            # Let git itself name the head, so the check does not repeat the
            # reading code it is checking.
            root = Path(__file__).resolve().parent.parent
            git_head = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
            )
            if git_head.returncode == 0:
                self.assertEqual(report.code_commit, git_head.stdout.strip())
            self.assertEqual(report.to_dict()["code_commit"], report.code_commit)

            # The task log is the tick registry, so the commit has to be in the line.
            buf = io.StringIO()
            rc = main(
                ["tick", "--state-dir", str(state_dir), "--dry-run"],
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                stdout=buf,
            )
            self.assertEqual(rc, EXIT_OK)
            self.assertIn(f"commit={report.code_commit or '-'}", buf.getvalue())

    def test_state_cleanup_and_default_state_dir(self) -> None:
        now = _utc(2026, 11, 22, 12, 0, 0)
        state = TimbreState(
            sent_keys={
                "old": {"status": "sent", "updated_at": format_utc_timestamp(now - timedelta(days=8))},
                "fresh": {"status": "sent", "updated_at": format_utc_timestamp(now - timedelta(days=1))},
            },
            hourly_sends={
                "proj-a": [
                    format_utc_timestamp(now - timedelta(minutes=61)),
                    format_utc_timestamp(now - timedelta(minutes=10)),
                ]
            },
        )
        state.cleanup(now)
        self.assertNotIn("old", state.sent_keys)
        self.assertIn("fresh", state.sent_keys)
        self.assertEqual(len(state.hourly_sends["proj-a"]), 1)

        mac_dir = default_state_dir(platform="darwin", home=Path("/Users/demo"))
        self.assertEqual(mac_dir, Path("/Users/demo/.local/state/timbre"))
        win_dir = default_state_dir(
            platform="win32",
            env={"LOCALAPPDATA": r"C:\Users\demo\AppData\Local"},
            home=Path("/Users/demo"),
        )
        self.assertTrue(str(win_dir).endswith("timbre"))
        self.assertIn("AppData", str(win_dir))

    def test_silence_cli_add_ls_rm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)

            # Initially empty
            buf = io.StringIO()
            rc = main(["silence", "ls", "--state-dir", str(state_dir)], stdout=buf)
            self.assertEqual(rc, EXIT_OK)
            self.assertEqual(buf.getvalue().strip(), "(none)")

            # Add
            buf = io.StringIO()
            rc = main(
                ["silence", "add", "proj-x", "--reason", "maintenance", "--state-dir", str(state_dir)],
                stdout=buf,
            )
            self.assertEqual(rc, EXIT_OK)
            self.assertIn("proj-x", buf.getvalue())

            # List JSON
            buf = io.StringIO()
            rc = main(["silence", "ls", "--json", "--state-dir", str(state_dir)], stdout=buf)
            self.assertEqual(rc, EXIT_OK)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["entries"]["proj-x"]["reason"], "maintenance")

            # Remove
            buf = io.StringIO()
            rc = main(["silence", "rm", "proj-x", "--state-dir", str(state_dir)], stdout=buf)
            self.assertEqual(rc, EXIT_OK)

            # Remove again -> exit 1
            buf = io.StringIO()
            rc = main(["silence", "rm", "proj-x", "--state-dir", str(state_dir)], stdout=buf)
            self.assertEqual(rc, 1)

    def test_autostart_render_darwin_and_win32_and_dry_run_install(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "repo"
            state_dir = Path(td) / "state"
            home_dir = Path(td) / "home"

            # Direct render checks
            plist_xml = render_macos_plist(
                repo_dir=repo_dir,
                python_bin="/usr/bin/python3",
                state_dir=state_dir,
                home_dir=home_dir,
            )
            parsed = plistlib.loads(plist_xml.encode("utf-8"))
            self.assertEqual(parsed["Label"], "ai.goncloud.timbre")
            self.assertEqual(parsed["StartInterval"], 60)
            self.assertIs(parsed["RunAtLoad"], True)
            self.assertIn("/opt/homebrew/bin", parsed["EnvironmentVariables"]["PATH"])
            self.assertIn(".local/bin", parsed["EnvironmentVariables"]["PATH"])

            win_args = render_windows_schtasks_args(
                repo_dir=Path(r"C:\dev\goncloud-timbre"),
                state_dir=Path(r"C:\Users\ehven\AppData\Local\timbre"),
            )
            self.assertEqual(win_args[0], "schtasks")
            self.assertIn("/RL", win_args)
            self.assertEqual(win_args[win_args.index("/RL") + 1], "LIMITED")
            tr_val = win_args[win_args.index("/TR") + 1]
            self.assertIn("run_tick.py", tr_val)
            self.assertLess(len(tr_val), 261)
            self.assertEqual(render_windows_uninstall_args(), ["schtasks", "/Delete", "/F", "/TN", "GoncloudTimbre"])

            # CLI autostart render --platform darwin -> valid plist XML
            buf_mac = io.StringIO()
            rc_mac = main(
                [
                    "autostart",
                    "render",
                    "--platform",
                    "darwin",
                    "--repo-dir",
                    str(repo_dir),
                    "--state-dir",
                    str(state_dir),
                ],
                stdout=buf_mac,
            )
            self.assertEqual(rc_mac, EXIT_OK)
            cli_parsed = plistlib.loads(buf_mac.getvalue().encode("utf-8"))
            self.assertEqual(cli_parsed["StartInterval"], 60)
            # The CLI resolves --repo-dir only when rendering for its own platform; on a
            # Windows host a darwin render keeps the path as given (8.3 short names included).
            expected_dir = repo_dir.resolve() if sys.platform == "darwin" else repo_dir
            self.assertEqual(cli_parsed["WorkingDirectory"], str(expected_dir))

            # CLI autostart render --platform win32 -> contains /RL LIMITED
            buf_win = io.StringIO()
            rc_win = main(
                [
                    "autostart",
                    "render",
                    "--platform",
                    "win32",
                    "--repo-dir",
                    str(repo_dir),
                    "--state-dir",
                    str(state_dir),
                ],
                stdout=buf_win,
            )
            self.assertEqual(rc_win, EXIT_OK)
            self.assertIn("/RL LIMITED", buf_win.getvalue())

            # Dry-run install/uninstall touches zero files and invokes zero commands
            called: list[list[str]] = []

            def spy_runner(cmd: list[str], timeout: float) -> CmdResult:
                called.append(cmd)
                return CmdResult(0, "", "")

            res_mac = install_autostart(
                platform="darwin",
                repo_dir=repo_dir,
                state_dir=state_dir,
                home_dir=home_dir,
                dry_run=True,
                runner=spy_runner,
            )
            self.assertTrue(res_mac["ok"])
            self.assertEqual(called, [])
            self.assertFalse((home_dir / "Library" / "LaunchAgents").exists())

            res_win = uninstall_autostart(
                platform="win32",
                dry_run=True,
                runner=spy_runner,
            )
            self.assertTrue(res_win["ok"])
            self.assertEqual(called, [])

    def test_ssh_telegram_argv_is_single_line_shell_safe(self) -> None:
        argv = _build_ssh_telegram_argv("goncloud", 10.0)
        self.assertIn("ssh", argv[0].lower())
        self.assertIn("goncloud", argv)
        remote_cmd = argv[-1]
        self.assertNotIn("\n", remote_cmd)
        self.assertIn("base64.b64decode", remote_cmd)

    def test_run_tick_pythonw_silent_on_offline_and_logs_uncaught_traceback(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        run_tick_path = repo_root / "run_tick.py"

        # 1. Offline 3 times with sys.stdout=sys.stderr=None -> rc=0 and empty task.stdout.log
        with tempfile.TemporaryDirectory() as td:
            offline_driver = (
                "import runpy, sys\n"
                "import timbre.lector as lector\n"
                "lector.resolve_ao_binary = lambda **kw: None\n"
                f"sys.argv = [{str(run_tick_path)!r}, '--state-dir', {td!r}]\n"
                "sys.stdout = None\n"
                "sys.stderr = None\n"
                f"runpy.run_path({str(run_tick_path)!r}, run_name='__main__')\n"
            )
            for _ in range(3):
                completed = subprocess.run(
                    [sys.executable, "-c", offline_driver],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(completed.returncode, 0, msg=completed.stderr)

            stdout_log = (Path(td) / "task.stdout.log").read_text(encoding="utf-8")
            self.assertEqual(stdout_log, "")

        # 2. Uncaught RuntimeError with sys.stdout=sys.stderr=None -> rc=1 and traceback in task.stderr.log
        with tempfile.TemporaryDirectory() as td:
            crash_driver = (
                "import runpy, sys\n"
                "import timbre.cli as cli\n"
                "def _boom(*a, **kw):\n"
                "    raise RuntimeError('BOOM_TRACEBACK')\n"
                "cli.main = _boom\n"
                f"sys.argv = [{str(run_tick_path)!r}, '--state-dir', {td!r}]\n"
                "sys.stdout = None\n"
                "sys.stderr = None\n"
                f"runpy.run_path({str(run_tick_path)!r}, run_name='__main__')\n"
            )
            completed = subprocess.run(
                [sys.executable, "-c", crash_driver],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 1)
            stderr_log = (Path(td) / "task.stderr.log").read_text(encoding="utf-8")
            self.assertIn("Traceback", stderr_log)
            self.assertIn("RuntimeError: BOOM_TRACEBACK", stderr_log)

    def test_autostart_render_matches_install_windows_cross_render_and_relative_state_dir(
        self,
    ) -> None:
        # 1. Mocked win32 host with sibling pythonw.exe: render and install --dry-run match /TR
        with tempfile.TemporaryDirectory() as td:
            py_dir = Path(td) / "py"
            py_dir.mkdir()
            fake_python = py_dir / "python.exe"
            fake_pythonw = py_dir / "pythonw.exe"
            fake_python.write_text("", encoding="utf-8")
            fake_pythonw.write_text("", encoding="utf-8")
            repo_dir = Path(td) / "repo"
            state_dir = Path(td) / "state"

            with (
                mock.patch("timbre.autostart.sys.platform", "win32"),
                mock.patch("timbre.autostart.sys.executable", str(fake_python)),
                mock.patch("timbre.cli.sys.platform", "win32"),
            ):
                buf_render = io.StringIO()
                rc_render = main(
                    [
                        "autostart",
                        "render",
                        "--platform",
                        "win32",
                        "--repo-dir",
                        str(repo_dir),
                        "--state-dir",
                        str(state_dir),
                        "--json",
                    ],
                    stdout=buf_render,
                )
                buf_install = io.StringIO()
                rc_install = main(
                    [
                        "autostart",
                        "install",
                        "--dry-run",
                        "--platform",
                        "win32",
                        "--repo-dir",
                        str(repo_dir),
                        "--state-dir",
                        str(state_dir),
                        "--json",
                    ],
                    stdout=buf_install,
                )
            self.assertEqual(rc_render, EXIT_OK)
            self.assertEqual(rc_install, EXIT_OK)
            render_args = json.loads(buf_render.getvalue())["args"]
            install_args = json.loads(buf_install.getvalue())["commands"][0]
            render_tr = render_args[render_args.index("/TR") + 1]
            install_tr = install_args[install_args.index("/TR") + 1]
            self.assertEqual(render_tr, install_tr)
            self.assertTrue(render_tr.startswith(f'"{fake_pythonw}"'))

        # 2. Cross-OS render on macOS for win32 keeps Windows paths without macOS CWD prefix
        with mock.patch("timbre.cli.sys.platform", "darwin"), mock.patch(
            "timbre.autostart.sys.platform", "darwin"
        ):
            buf_cross = io.StringIO()
            rc_cross = main(
                [
                    "autostart",
                    "render",
                    "--platform",
                    "win32",
                    "--repo-dir",
                    r"C:\Users\gon\dev\goncloud-timbre",
                    "--state-dir",
                    r"C:\Users\gon\AppData\Local\timbre",
                    "--json",
                ],
                stdout=buf_cross,
            )
            self.assertEqual(rc_cross, EXIT_OK)
            cross_args = json.loads(buf_cross.getvalue())["args"]
            cross_tr = cross_args[cross_args.index("/TR") + 1]
            self.assertTrue(
                cross_tr.startswith(
                    '"pyw.exe" "C:\\Users\\gon\\dev\\goncloud-timbre\\run_tick.py"'
                ),
                msg=f"unexpected cross_tr={cross_tr!r}",
            )
            self.assertIn(r'--state-dir "C:\Users\gon\AppData\Local\timbre"', cross_tr)

            # 3. Same-OS render on macOS with relative --state-dir resolves absolute paths in plist
            buf_rel = io.StringIO()
            rc_rel = main(
                [
                    "autostart",
                    "render",
                    "--platform",
                    "darwin",
                    "--state-dir",
                    "rel/state",
                ],
                stdout=buf_rel,
            )
            self.assertEqual(rc_rel, EXIT_OK)
            parsed = plistlib.loads(buf_rel.getvalue().encode("utf-8"))
            expected_abs = str(Path("rel/state").resolve())
            self.assertTrue(Path(expected_abs).is_absolute())
            prog_args = parsed["ProgramArguments"]
            self.assertEqual(prog_args[prog_args.index("--state-dir") + 1], expected_abs)
            self.assertEqual(
                parsed["StandardOutPath"],
                str(Path(expected_abs) / "launchd.stdout.log"),
            )

    def test_cli_handles_ascii_and_cp1252_stdout_without_unicode_encode_error(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent

        env_ascii = dict(os.environ)
        env_ascii["PYTHONIOENCODING"] = "ascii"
        env_ascii["PYTHONUTF8"] = "0"
        res_ascii = subprocess.run(
            [sys.executable, "-m", "timbre", "rules", "show"],
            cwd=str(repo_root),
            env=env_ascii,
            capture_output=True,
            check=False,
        )
        self.assertEqual(res_ascii.returncode, 0, msg=res_ascii.stderr.decode("utf-8", "replace"))

        with tempfile.TemporaryDirectory() as td:
            rules_dir = Path(td)
            (rules_dir / "orchestrator.md").write_text(
                "Regla: 🚀 ✅ verificar PR\n", encoding="utf-8"
            )
            (rules_dir / "worker.md").write_text("Regla worker: acción\n", encoding="utf-8")

            env_cp1252 = dict(os.environ)
            env_cp1252["PYTHONIOENCODING"] = "cp1252"
            env_cp1252["PYTHONUTF8"] = "0"
            res_cp1252 = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "timbre",
                    "rules",
                    "show",
                    "--rules-dir",
                    td,
                    "--json",
                ],
                cwd=str(repo_root),
                env=env_cp1252,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                res_cp1252.returncode, 0, msg=res_cp1252.stderr.decode("utf-8", "replace")
            )
            parsed = json.loads(res_cp1252.stdout.decode("utf-8"))
            self.assertEqual(parsed["orchestrator_rules"], "Regla: 🚀 ✅ verificar PR")

            # Also verify non-reconfigurable narrow-encoding stream emits valid JSON for non-BMP emojis
            class _StrictCp1252Stream:
                encoding = "cp1252"

                def __init__(self) -> None:
                    self.chunks: list[str] = []

                def write(self, text: str) -> int:
                    text.encode("cp1252")  # raises UnicodeEncodeError on 🚀 and ✅
                    self.chunks.append(text)
                    return len(text)

                def flush(self) -> None:
                    pass

            strict_stream = _StrictCp1252Stream()
            rc_strict = main(
                ["rules", "show", "--rules-dir", td, "--json"],
                stdout=strict_stream,  # type: ignore[arg-type]
            )
            self.assertEqual(rc_strict, EXIT_OK)
            strict_parsed = json.loads("".join(strict_stream.chunks))
            self.assertEqual(strict_parsed["orchestrator_rules"], "Regla: 🚀 ✅ verificar PR")

    def test_david_telegram_alerts_use_plain_spanish_and_friendly_machine_names(self) -> None:
        from timbre.dispatch import _format_david_hecho_message, _friendly_machine_name
        from timbre.models import Hecho

        self.assertEqual(_friendly_machine_name("Mac.lan"), "MacBook Pro")
        self.assertEqual(_friendly_machine_name("Gons-Mac-Mini-2.local"), "Mac Mini")
        self.assertEqual(_friendly_machine_name("Gon-PC"), "Gon-PC")

        f4 = Hecho(
            kind="F4_orch_terminated",
            project_id="goncloud-orbit",
            target="david",
            orchestrator_id="orch-1",
            fact_key="f4:goncloud-orbit:orch-1:2026-11-22T10:00:00Z",
            detected_at=_utc(2026, 11, 22, 10, 0, 0),
            summary="orchestrator orch-1 terminated with pending work in goncloud-orbit",
        )
        msg_f4 = _format_david_hecho_message(f4, "Mac.lan")
        self.assertIn("MacBook Pro", msg_f4)
        self.assertIn("Se cerró el coordinador", msg_f4)
        self.assertNotIn("F4_orch_terminated", msg_f4)

        f5 = Hecho(
            kind="F5_stalled_2h",
            project_id="orbit-temporada-01",
            target="david",
            orchestrator_id="orch-1",
            fact_key="f5:orbit-temporada-01:2026-11-22T08:00:00Z",
            detected_at=_utc(2026, 11, 22, 10, 0, 0),
            summary="project orbit-temporada-01 stalled for 7200s with pending work",
        )
        msg_f5 = _format_david_hecho_message(f5, "Gons-Mac-Mini-2.local")
        self.assertIn("Mac Mini", msg_f5)
        self.assertIn("más de 2 horas sin avance", msg_f5)
        self.assertNotIn("F5_stalled_2h", msg_f5)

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
