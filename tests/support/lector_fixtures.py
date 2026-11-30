"""The runner double and payload builders shared by the split lector tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from timbre.cli import EXIT_CLI_CONTRACT_ERROR, EXIT_DAEMON_OFFLINE, EXIT_OK, main
from timbre.detector import detect
from timbre.ledger import Baseline
from timbre.lector import (
    MACOS_AO_FALLBACK,
    parse_github_repo,
    parse_utc_timestamp,
    read_foto,
    resolve_ao_binary,
    resolve_gh_binary,
)
from timbre.guard import CmdResult
from timbre.prs import reduce_ci_rollup
from timbre.models import (
    SCHEMA_VERSION,
    CliContractError,
    DaemonOffline,
    Foto,
    FotoOk,
    GapScope,
    ReadGap,
    format_utc_timestamp,
)
from timbre.quota import classify_provider_stop


def _ok(payload: object, *, crlf: bool = False) -> CmdResult:
    text = json.dumps(payload)
    if crlf:
        text = text.replace("\n", "\r\n") + "\r\n"
    return CmdResult(returncode=0, stdout=text, stderr="")


class FakeRunner:
    """Deterministic fake CommandRunner keyed by argv tuples."""

    def __init__(self, responses: dict[tuple[str, ...], CmdResult]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, ...]] = []

    def _synthesized_session_get(self, cmd: list[str]) -> CmdResult | None:
        if not (
            len(cmd) == 9
            and cmd[1] == "session"
            and cmd[2] == "get"
            and cmd[4] == "--transcript"
        ):
            return None
        session_id = cmd[3]
        for key, response in self.responses.items():
            if not (len(key) == 6 and key[1:5] == ("session", "ls", "-a", "--include-terminated")):
                continue
            try:
                payload = json.loads(response.stdout.lstrip("\ufeff"))
            except (json.JSONDecodeError, AttributeError):
                continue
            for session in payload.get("data") or []:
                if session.get("id") != session_id:
                    continue
                last_at = session.get("lastActivityAt")
                activity = session.get("activity")
                state = "running" if activity == "active" else "completed"
                turn: dict[str, object] = {
                    "id": f"turn-{session_id}-{last_at}",
                    "state": state,
                    "requestedAt": last_at,
                }
                if state == "completed":
                    turn["completedAt"] = last_at
                return _ok({"transcript": {"turns": [turn]}})
        return None

    def __call__(self, cmd: list[str], timeout: float) -> CmdResult:
        key = tuple(cmd)
        self.calls.append(key)
        if key in self.responses:
            return self.responses[key]
        synthesized = self._synthesized_session_get(cmd)
        if synthesized is not None:
            return synthesized
        raise AssertionError(f"Unexpected command invoked: {cmd!r}")


def _ao_status_ready() -> dict[str, object]:
    return {
        "state": "ready",
        "pid": 21069,
        "port": 3001,
        "executablePath": MACOS_AO_FALLBACK,
        "startedAt": "2026-11-18T03:22:17.252917Z",
        "uptime": "114h40m20s",
        "health": "ok",
        "ready": "ready",
    }


def _ao_version_ok() -> CmdResult:
    return CmdResult(
        returncode=0,
        stdout="ao version 0.15.3 commit dec37bc9941e built 2026-11-16T15:58:11Z\n",
        stderr="",
    )


__all__ = ["FakeRunner", "_ao_status_ready", "_ao_version_ok", "_ok"]
