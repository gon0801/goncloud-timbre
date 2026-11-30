"""Fixtures shared by the split tick tests: the AO double, its notifier and builders."""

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


def _utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def _seed_state(state_dir: Path, **fields: Any) -> None:
    """Write a v1 `state.json` directly: the tests seed the file, not the ledger."""
    payload: dict[str, Any] = {"version": 1}
    for key, value in fields.items():
        if key == "quota_wait" and isinstance(value, dict):
            payload[key] = {
                pid: wait.to_dict() if isinstance(wait, QuotaWait) else wait
                for pid, wait in value.items()
            }
        else:
            payload[key] = value
    atomic_write_json(state_dir / "state.json", payload)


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


__all__ = [
    "FakeAoWorld",
    "FakeNotifier",
    "_f1_summary",
    "_make_ao_session_json",
    "_pr_payload",
    "_seed_state",
    "_turn",
    "_utc",
    "_write_reports_db",
    "BALANCE_ERROR_1745",
    "QUOTA_ERROR_2311",
    "QUOTA_ERROR_2411",
]
