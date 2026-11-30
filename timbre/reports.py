"""Read AO's stored reports without ever writing to `ao.db`.

The public CLI has no read for a report the coordinator never received (measured
2026-11-23); this is the one exception to the CLI-only rule, opened `mode=ro`. Any
failure degrades to no reports plus a message, never to a dead tick.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import quote

from timbre.models import QUIET_REPORT_STATES, PendingReport, parse_utc_timestamp

REPORT_READ_LIMIT = 200
REPORT_READ_TIMEOUT_SECONDS = 3.0
# SQLite caps host parameters at 999; a machine accumulates sessions over months, so
# the ids go in chunks instead of one `IN (...)`.
REPORT_SESSION_CHUNK = 400

_REPORT_CREATED_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s*([+-])(\d{2}):?(\d{2})(?:\s+UTC)?$"
)


def parse_report_timestamp(raw: str) -> datetime:
    """Parse AO's `reports.created_at`, as stored: '2026-11-24 17:44:15.6168078 +0000 UTC'."""
    if not isinstance(raw, str):
        raise ValueError(f"expected string, got {type(raw).__name__}")
    match = _REPORT_CREATED_RE.match(raw.strip())
    if not match:
        raise ValueError(f"invalid report timestamp: {raw!r}")
    date_part, clock, sign, hours, minutes = match.groups()
    return parse_utc_timestamp(f"{date_part}T{clock}{sign}{hours}:{minutes}")


def _parse_report_row(row: Any) -> PendingReport | None:
    if not isinstance(row, tuple) or len(row) != 5:
        return None
    report_id, session_id, project_id, state, created_raw = row
    if not all(
        isinstance(value, str)
        for value in (report_id, session_id, project_id, state, created_raw)
    ):
        return None
    try:
        created_at = parse_report_timestamp(created_raw)
    except ValueError:
        return None
    return PendingReport(
        id=report_id,
        session_id=session_id,
        project_id=project_id,
        state=state,
        created_at=created_at,
    )


def _read_pending_reports(
    data_dir: Any,
    *,
    session_ids: frozenset[str],
) -> tuple[tuple[PendingReport, ...], str | None]:
    """Read the reports AO stored and never delivered, without writing anything.

    The public CLI has no read for them (measured 2026-11-23), and the row is the
    only record of a report a CLI-driven coordinator never receives. The path comes
    from `ao status --json`; the connection is `mode=ro` on that file. Any failure
    degrades to no reports plus a message, never to a dead tick.
    """
    if not isinstance(data_dir, str) or not data_dir.strip() or not session_ids:
        return (), None
    db_path = Path(data_dir) / "ao.db"
    if not db_path.is_file():
        return (), None
    uri = "file:" + quote(db_path.as_posix(), safe="/:") + "?mode=ro"
    quiet_states = sorted(QUIET_REPORT_STATES)
    quiet_clause = ""
    if quiet_states:
        quiet_clause = " AND state NOT IN (" + ",".join("?" for _ in quiet_states) + ")"
    sql_head = (
        "SELECT id, session_id, project_id, state, created_at FROM reports"
        f" WHERE delivery_state = 'pending'{quiet_clause}"
        " AND session_id IN ("
    )
    sql_tail = f") ORDER BY created_at DESC, id DESC LIMIT {REPORT_READ_LIMIT}"

    try:
        conn = sqlite3.connect(uri, uri=True, timeout=REPORT_READ_TIMEOUT_SECONDS)
    except sqlite3.Error as exc:
        return (), f"no pude leer los reportes de {db_path.name}: {exc}"

    reports: list[PendingReport] = []
    try:
        ids = sorted(session_ids)
        for start in range(0, len(ids), REPORT_SESSION_CHUNK):
            chunk = ids[start : start + REPORT_SESSION_CHUNK]
            sql = sql_head + ",".join("?" for _ in chunk) + sql_tail
            for row in conn.execute(sql, (*quiet_states, *chunk)):
                report = _parse_report_row(row)
                if report is not None:
                    reports.append(report)
    except sqlite3.Error as exc:
        return (), f"no pude leer los reportes de {db_path.name}: {exc}"
    finally:
        conn.close()
    return tuple(reports), None
