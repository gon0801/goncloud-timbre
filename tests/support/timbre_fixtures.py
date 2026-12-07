"""Fixtures shared by the split tick tests: session/PR builders and seeded state."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sqlite3
from typing import Any

from timbre.models import format_utc_timestamp
from timbre.quota import QuotaWait
from timbre.store import atomic_write_json

from support import _utc


def _seed_state(state_dir: Path, **fields: Any) -> None:
    """Write a v2 `state.json` directly: the tests seed the file, not the ledger."""
    payload: dict[str, Any] = {"version": 2}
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
