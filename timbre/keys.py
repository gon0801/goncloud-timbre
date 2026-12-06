"""The `fact_key` of each alert, built in one place.

A key says what one episode is. Changing a format resends every alert already
delivered under the old one, so each format is pinned by a test with a literal
(`tests/test_keys.py`), taken from the redacted production states.
"""

from __future__ import annotations

from datetime import datetime
import hashlib

from timbre.models import CiState, SessionSnapshot, format_utc_timestamp


def f1(project_id: str, session_id: str, idle_at: datetime | str) -> str:
    """One idle spell of a worker, keyed by the activity it went idle after.

    `idle_at` may come already formatted: the spell a delivered cut covers is kept
    in the state as text, and comparing it must not reformat what was stored.
    """
    stamp = idle_at if isinstance(idle_at, str) else format_utc_timestamp(idle_at)
    return f"f1:{project_id}:{session_id}:{stamp}"


def f2a(project_id: str, pr_number: int, head_sha: str) -> str:
    """A PR approved on one head."""
    return f"f2a:{project_id}:pr{pr_number}:{head_sha}"


def f2b(project_id: str, pr_number: int, head_sha: str, ci_state: CiState) -> str:
    """The CI of one head finished, with the state it finished in."""
    return f"f2b:{project_id}:pr{pr_number}:{head_sha}:{ci_state}"


def f3a(project_id: str, pr_number: int, run_id: str) -> str:
    """A review run cancelled or failed."""
    return f"f3a:{project_id}:pr{pr_number}:{run_id}"


def f3b(project_id: str, pr_number: int, run_id: str) -> str:
    """A review run stuck running or pending."""
    return f"f3b:{project_id}:pr{pr_number}:{run_id}"


def f4(project_id: str, orchestrator_id: str, updated_at: datetime) -> str:
    """A coordinator that ended with work pending, keyed by its last update."""
    return f"f4:{project_id}:{orchestrator_id}:{format_utc_timestamp(updated_at)}"


def f5(project_id: str, last_move: datetime, bucket: int, *, to_orch: bool) -> str:
    """A stalled project: one key per two-hour bucket since its last move.

    The same stall goes to David (`f5`) and to the coordinator (`f5o`).
    """
    prefix = "f5o" if to_orch else "f5"
    return f"{prefix}:{project_id}:{format_utc_timestamp(last_move)}:{bucket}"


def f6(project_id: str, session_id: str, since: datetime) -> str:
    """A worker silent since `since`: one notice per stall."""
    return f"f6:{project_id}:{session_id}:{format_utc_timestamp(since)}"


def f7(project_id: str, session_id: str, turn_id: str) -> str:
    """A turn AO cut for silence."""
    return f"f7:{project_id}:{session_id}:{turn_id}"


def f8(project_id: str, session_id: str, report_id: str) -> str:
    """The newest report a worker left that AO never delivered."""
    return f"f8:{project_id}:{session_id}:{report_id}"


def f9(project_id: str, session_id: str) -> str:
    """The one F9 episode of a worker: its first appearance."""
    return f"f9:{project_id}:{session_id}"


def f10(project_id: str, session_id: str, turn_id: str) -> str:
    """A live worker whose last turn ended without its own reply, keyed by the turn."""
    return f"f10:{project_id}:{session_id}:{turn_id}"


def f11(project_id: str, orch_id: str, entry_id: str) -> str:
    """A project explicitly closed by its coordinator, keyed by the closing message."""
    return f"f11:{project_id}:{orch_id}:{entry_id}"


def quota_probe(project_id: str, source_turn_id: str, probe_seq: int) -> str:
    """One probe of a quota wait; the source turn identifies the incident."""
    return f"qback:{project_id}:{source_turn_id}:{probe_seq}"


def quota_enter(project_id: str, source_turn_id: str) -> str:
    """The one notice to David that a project entered a quota wait."""
    return f"quota_enter:{project_id}:{source_turn_id}"


def nonstandard(machine: str, session: SessionSnapshot) -> str:
    """A session in an activity Timbre does not wake: one alert per session and kind."""
    if session.activity == "waiting_input":
        return f"nonstd:{machine}:{session.id}:waiting_input"
    raw = session.activity_detail or "unknown"
    return f"nonstd:{machine}:{session.id}:unknown:{raw}"


def escalation(project_id: str, at: datetime) -> str:
    """The escalation to David when a coordinator stopped answering."""
    return f"escalate_unresponsive:{project_id}:{format_utc_timestamp(at)}"


def drift(machine: str, ao_version: str, template: str) -> str:
    """AO answered a command in a shape Timbre does not know: one alert per template.

    The template carries no ids (`ao review ls <session> --json`), so one drift sounds
    once per machine and AO version, not once per session (B2). A global command's
    template is the command itself, so its key is the one it always had.
    """
    return f"cli_drift:{machine}:{ao_version}:{template}"


def unreadable(machine: str, project_id: str, since: datetime) -> str:
    """A project left unread since `since`: one alert per episode (plan §3.4)."""
    return f"unreadable:{machine}:{project_id}:{format_utc_timestamp(since)}"


def remigrated_v1(machine: str, fingerprint: str) -> str:
    """A v1 file found again after a migration: one Telegram per file fingerprint."""
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:16]
    return f"remigrated_v1:{machine}:{digest}"


def parse_f1(fact_key: str) -> tuple[str, str, str] | None:
    """`(project_id, session_id, idle_at)` of an F1 key, or None if it is not one."""
    parts = fact_key.split(":", 3)
    if len(parts) != 4 or parts[0] != "f1":
        return None
    return parts[1], parts[2], parts[3]


def parse_f9(fact_key: str) -> tuple[str, str] | None:
    """`(project_id, session_id)` of an F9 key, or None if it is not one."""
    parts = fact_key.split(":", 2)
    if len(parts) != 3 or parts[0] != "f9":
        return None
    return parts[1], parts[2]


def client_message_id(notice_key: str) -> str:
    """The deterministic 24-hex idempotency key `ao send` gets for a notice."""
    return hashlib.sha256(notice_key.encode("utf-8")).hexdigest()[:24]
