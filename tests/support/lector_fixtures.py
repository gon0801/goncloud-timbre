"""Payload builders shared by the split lector tests."""

from __future__ import annotations

import json

from timbre.guard import CmdResult
from timbre.lector import MACOS_AO_FALLBACK


def _ok(payload: object, *, crlf: bool = False) -> CmdResult:
    text = json.dumps(payload)
    if crlf:
        text = text.replace("\n", "\r\n") + "\r\n"
    return CmdResult(returncode=0, stdout=text, stderr="")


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


__all__ = ["_ao_status_ready", "_ao_version_ok", "_ok"]
