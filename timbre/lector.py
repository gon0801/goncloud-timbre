"""Read-only collector for Agent Orchestrator and GitHub PR state."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import ntpath
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import sys
from typing import Any
from urllib.parse import quote

from timbre.guard import (
    GH_PR_LIST_LIMIT,
    CmdResult,
    CommandRunner,
    is_valid_github_repo,
    run_guarded,
    run_subprocess,
)

from timbre.models import (
    SCHEMA_VERSION,
    QUIET_REPORT_STATES,
    RAW_ACTIVITY_STATES,
    normalize_review_status,
    VALID_SESSION_ROLES,
    VALID_TURN_STATES,
    CiState,
    CliContractError,
    DaemonOffline,
    Foto,
    FotoOk,
    PendingReport,
    ProjectInfo,
    PrSnapshot,
    ProgressSnapshot,
    ReadOutcome,
    ReviewSnapshot,
    SessionSnapshot,
    TurnSnapshot,
    format_utc_timestamp,
    parse_utc_timestamp,
)

MACOS_AO_FALLBACK = "/Applications/Agent Orchestrator.app/Contents/Resources/daemon/ao"
WINDOWS_GH_FALLBACK = r"C:\Program Files\GitHub CLI\gh.exe"
REPO_CACHE_VERSION = 1
DEFAULT_CACHE_TTL_SECONDS = 900.0
DEFAULT_AO_TIMEOUT = 10.0
DEFAULT_GH_TIMEOUT = 15.0
POST_CRASH_PR_GRACE_SECONDS = 86400.0
# Measured 2026-11-24: one message or activity expands to several entries, and a
# 20-message window ended exactly on two injected prompts, hiding the worker's last
# command 17 s earlier. 60 covered the whole 119 minute turn. The window is only one
# half of the fix: `progress_covers_turn` says when it did not reach the turn's start.
TURN_TRANSCRIPT_ENTRIES = 60
TURN_TRANSCRIPT_RETRY_ENTRIES = 120
# The provider quota error that carries "reset at" measured 320 characters on
# 2026-11-24. At cap 200 the CLI omitted the middle, which is where the reset time
# lives, so the reader never saw it. Cap 400 keeps the whole error with headroom.
TURN_TRANSCRIPT_CAP = 400
TURN_TRANSCRIPT_FULL_CAP = 0
_TRUNCATED_FIELD_RE = re.compile(r"\[\.\.\. \d+ chars omitted \.\.\.\]")
_FINISHED_TURN_STATES: frozenset[str] = frozenset({"completed", "failed", "recovered"})
_RUNNING_TURN_STATES: frozenset[str] = frozenset({"running"})
_NO_TRANSCRIPT_MARKERS: tuple[str, ...] = (
    "no durable transcript",
    "terminal ui",
)

_SEMVER_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][\w.-]+)?)\b")
_GITHUB_SSH_RE = re.compile(
    r"^(?:ssh://)?git@github\.com[:/](?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
_GITHUB_HTTPS_RE = re.compile(
    r"^https?://(?:[^/@]+@)?github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)

_FAILING_CONCLUSIONS: frozenset[str] = frozenset(
    {"failure", "error", "timed_out", "cancelled", "action_required", "startup_failure"}
)
_PENDING_STATUSES: frozenset[str] = frozenset(
    {"pending", "in_progress", "queued", "expected", "waiting", "requested"}
)
_PASSING_CONCLUSIONS: frozenset[str] = frozenset({"success", "neutral", "skipped"})

_DAEMON_OFFLINE_PATTERNS: tuple[str, ...] = (
    "connection refused",
    "daemon is not running",
    "daemon not running",
    "no such file or directory",
    "connectex",
    "cannot connect",
    "not reachable",
    "unreachable",
)


def resolve_ao_binary(
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    platform: str | None = None,
    exists: Callable[[str], bool] | None = None,
) -> str | None:
    """Resolve the Agent Orchestrator CLI binary path."""
    active_env = os.environ if env is None else env
    active_which = shutil.which if which is None else which
    active_platform = sys.platform if platform is None else platform
    active_exists = os.path.isfile if exists is None else exists

    override = active_env.get("TIMBRE_AO_BIN", "").strip()
    if override:
        return override

    on_path = active_which("ao")
    if on_path:
        return on_path

    if active_platform == "darwin":
        if active_exists(MACOS_AO_FALLBACK):
            return MACOS_AO_FALLBACK
    elif active_platform.startswith("win"):
        local_app_data = active_env.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            candidate = ntpath.join(
                local_app_data,
                "Programs",
                "agent-orchestrator",
                "resources",
                "daemon",
                "ao.exe",
            )
            if active_exists(candidate):
                return candidate

    return None


def resolve_gh_binary(
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    platform: str | None = None,
    exists: Callable[[str], bool] | None = None,
) -> str | None:
    """Resolve the GitHub CLI binary path."""
    active_env = os.environ if env is None else env
    active_which = shutil.which if which is None else which
    active_platform = sys.platform if platform is None else platform
    active_exists = os.path.isfile if exists is None else exists

    override = active_env.get("TIMBRE_GH_BIN", "").strip()
    if override:
        return override

    on_path = active_which("gh")
    if on_path:
        return on_path

    candidates: list[str] = []
    if active_platform.startswith("win"):
        program_files = active_env.get("ProgramFiles", "").strip()
        if program_files:
            candidates.append(ntpath.join(program_files, "GitHub CLI", "gh.exe"))
        if WINDOWS_GH_FALLBACK not in candidates:
            candidates.append(WINDOWS_GH_FALLBACK)
    else:
        home = active_env.get("HOME", "").strip() or os.path.expanduser("~")
        candidates.extend(
            [
                "/opt/homebrew/bin/gh",
                os.path.join(home, ".local", "bin", "gh"),
                "/usr/local/bin/gh",
            ]
        )

    for candidate in candidates:
        if active_exists(candidate):
            return candidate
    return None


def parse_github_repo(repo_url: str | None) -> str | None:
    """Extract 'owner/repo' from a GitHub SSH or HTTPS URL; None for local/other URLs."""
    if not isinstance(repo_url, str):
        return None
    cleaned = repo_url.strip()
    if not cleaned:
        return None
    for pattern in (_GITHUB_SSH_RE, _GITHUB_HTTPS_RE):
        match = pattern.match(cleaned)
        if match:
            owner = match.group("owner")
            repo = match.group("repo")
            if owner not in {".", ".."} and repo not in {".", ".."}:
                return f"{owner}/{repo}"
    return None


def reduce_ci_rollup(rollup: list[dict[str, Any]] | None) -> CiState:
    """Reduce GitHub statusCheckRollup (CheckRun + StatusContext) to a single CiState."""
    if not rollup:
        return "none"

    has_failing = False
    has_pending = False
    has_passing = False
    has_unknown = False

    for entry in rollup:
        if not isinstance(entry, Mapping):
            has_unknown = True
            continue

        typename = str(entry.get("__typename", "")).strip()
        is_status_context = typename == "StatusContext" or (
            "state" in entry and "status" not in entry and "conclusion" not in entry
        )

        if is_status_context:
            state = str(entry.get("state") or "").strip().lower()
            if state in _FAILING_CONCLUSIONS:
                has_failing = True
            elif state in _PENDING_STATUSES:
                has_pending = True
            elif state in _PASSING_CONCLUSIONS:
                has_passing = True
            else:
                has_unknown = True
            continue

        status = str(entry.get("status") or "").strip().lower()
        conclusion = str(entry.get("conclusion") or "").strip().lower()

        if status in _PENDING_STATUSES:
            has_pending = True
        elif conclusion in _FAILING_CONCLUSIONS:
            has_failing = True
        elif conclusion in _PENDING_STATUSES:
            has_pending = True
        elif conclusion in _PASSING_CONCLUSIONS:
            has_passing = True
        elif status == "completed" and not conclusion:
            has_unknown = True
        else:
            has_unknown = True

    if has_failing:
        return "failing"
    if has_pending:
        return "pending"
    if has_passing and not has_unknown:
        return "passing"
    if has_unknown:
        return "unknown"
    return "none"


def _is_daemon_unreachable(result: CmdResult) -> bool:
    # 124 = command timeout; 3221225786 / -1073741510 = Windows STATUS_CONTROL_C_EXIT (transient interrupt)
    if result.returncode in (124, 3221225786, -1073741510):
        return True
    combined = f"{result.stderr}\n{result.stdout}".lower()
    return any(marker in combined for marker in _DAEMON_OFFLINE_PATTERNS)


def _format_cmd_error(result: CmdResult) -> str:
    detail = result.stderr.strip() or result.stdout.strip()
    if detail:
        return detail.splitlines()[0]
    return f"exit code {result.returncode}"


def _parse_json(raw: str) -> tuple[Any, str | None]:
    try:
        return json.loads(raw.lstrip("\ufeff")), None
    except json.JSONDecodeError as exc:
        return None, f"malformed JSON: {exc}"


def _read_ao_version(ao_bin: str, runner: CommandRunner, timeout: float) -> str:
    res = run_guarded(runner, [ao_bin, "--version"], timeout, scope="read")
    if res.returncode != 0:
        return "unknown"
    text = (res.stdout or res.stderr).strip()
    if not text:
        return "unknown"
    match = _SEMVER_RE.search(text)
    if match:
        return match.group(1)
    return text.splitlines()[0].strip()


def _load_repo_cache(path: Path) -> dict[str, tuple[str | None, datetime]]:
    try:
        raw = path.read_text(encoding="utf-8")
        payload = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != REPO_CACHE_VERSION:
        return {}
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return {}

    loaded: dict[str, tuple[str | None, datetime]] = {}
    for project_id, item in entries.items():
        if not isinstance(project_id, str) or not isinstance(item, dict):
            continue
        repo = item.get("github_repo")
        cached_at_raw = item.get("cached_at")
        if repo is not None:
            if not isinstance(repo, str) or not is_valid_github_repo(repo):
                continue
        if not isinstance(cached_at_raw, str):
            continue
        try:
            cached_at = parse_utc_timestamp(cached_at_raw)
        except ValueError:
            continue
        loaded[project_id] = (repo, cached_at)
    return loaded


def _save_repo_cache(path: Path, entries: Mapping[str, tuple[str | None, datetime]]) -> None:
    payload = {
        "version": REPO_CACHE_VERSION,
        "entries": {
            project_id: {
                "github_repo": repo,
                "cached_at": format_utc_timestamp(cached_at),
            }
            for project_id, (repo, cached_at) in sorted(entries.items())
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def parse_session_item(item: Any) -> SessionSnapshot | None | str:
    if not isinstance(item, dict):
        return "session item is not an object"

    required_str_keys = ("id", "role", "status", "activity", "lastActivityAt", "updatedAt")
    for key in required_str_keys:
        val = item.get(key)
        if not isinstance(val, str) or not val:
            return f"missing or invalid required field {key!r}"

    project_id = item.get("projectId")
    if not isinstance(project_id, str):
        return "missing or invalid required field 'projectId'"

    session_id = item["id"]
    if not session_id.strip() or session_id.startswith("-"):
        return f"invalid required field 'id': {session_id!r}"

    if project_id and (not project_id.strip() or project_id.startswith("-")):
        return f"invalid required field 'projectId': {project_id!r}"

    if "isTerminated" not in item or not isinstance(item["isTerminated"], bool):
        return "missing or invalid required field 'isTerminated'"

    role = item["role"]
    if role not in VALID_SESSION_ROLES:
        return f"unsupported session role {role!r}"

    raw_activity = item["activity"]
    if raw_activity in RAW_ACTIVITY_STATES:
        activity = raw_activity
        activity_detail = None
    else:
        activity = "unknown"
        activity_detail = raw_activity

    try:
        last_activity_at = parse_utc_timestamp(item["lastActivityAt"])
    except ValueError as exc:
        return f"invalid 'lastActivityAt': {exc}"

    try:
        updated_at = parse_utc_timestamp(item["updatedAt"])
    except ValueError as exc:
        return f"invalid 'updatedAt': {exc}"

    raw_prs = item.get("prs", [])
    if raw_prs is None:
        pr_numbers: tuple[int, ...] = ()
    elif isinstance(raw_prs, list):
        nums: list[int] = []
        for pr in raw_prs:
            if not isinstance(pr, dict):
                return "session 'prs' entry is not an object"
            num = pr.get("number")
            if isinstance(num, bool) or not isinstance(num, int):
                return "session 'prs' entry missing integer 'number'"
            nums.append(num)
        pr_numbers = tuple(nums)
    else:
        return "field 'prs' must be a list"

    if project_id == "":
        return None

    return SessionSnapshot(
        id=session_id,
        project_id=project_id,
        role=role,
        status=item["status"],
        activity=activity,
        is_terminated=item["isTerminated"],
        last_activity_at=last_activity_at,
        updated_at=updated_at,
        pr_numbers=pr_numbers,
        activity_detail=activity_detail,
    )


def _parse_review_list(
    payload: Any,
    session: SessionSnapshot,
) -> list[ReviewSnapshot] | str:
    if not isinstance(payload, dict):
        return "review payload is not an object"
    if "reviews" not in payload:
        return "missing required field 'reviews'"
    raw_reviews = payload["reviews"]
    if raw_reviews is None:
        return []
    if not isinstance(raw_reviews, list):
        return "field 'reviews' must be a list"

    snapshots: list[ReviewSnapshot] = []
    for item in raw_reviews:
        if not isinstance(item, dict):
            return "review item is not an object"
        pr_number = item.get("prNumber")
        if isinstance(pr_number, bool) or not isinstance(pr_number, int):
            return "review item missing integer 'prNumber'"

        latest_run = item.get("latestRun")
        if latest_run is None:
            continue
        if not isinstance(latest_run, dict):
            return "review item 'latestRun' must be an object"

        run_id = latest_run.get("id")
        if not isinstance(run_id, str) or not run_id:
            return "review latestRun missing string 'id'"

        raw_status = latest_run.get("status")
        if not isinstance(raw_status, str) or not raw_status:
            return f"review latestRun has invalid 'status': {raw_status!r}"
        status = normalize_review_status(raw_status)

        target_sha = latest_run.get("targetSha")
        if target_sha is None:
            target_sha = item.get("targetSha")
        if not isinstance(target_sha, str) or not target_sha:
            return "review latestRun missing string 'targetSha'"

        raw_verdict = latest_run.get("verdict")
        if raw_verdict is None:
            verdict = ""
        elif isinstance(raw_verdict, str):
            verdict = raw_verdict
        else:
            return "review latestRun 'verdict' must be a string"

        created_at_raw = latest_run.get("createdAt")
        if not isinstance(created_at_raw, str):
            return "review latestRun missing string 'createdAt'"
        try:
            created_at = parse_utc_timestamp(created_at_raw)
        except ValueError as exc:
            return f"review latestRun invalid 'createdAt': {exc}"

        raw_session_id = latest_run.get("sessionId")
        if raw_session_id is None:
            session_id = session.id
        elif isinstance(raw_session_id, str) and raw_session_id:
            session_id = raw_session_id
        else:
            return "review latestRun 'sessionId' must be a non-empty string"

        snapshots.append(
            ReviewSnapshot(
                session_id=session_id,
                project_id=session.project_id,
                pr_number=pr_number,
                target_sha=target_sha,
                run_id=run_id,
                status=status,
                verdict=verdict,
                created_at=created_at,
            )
        )
    return snapshots


def _attribute_pr_projects(
    pr_number: int,
    pr_updated_at: datetime,
    candidate_project_ids: list[str],
    pr_owners: Mapping[int, set[str]],
    active_worker_project_ids: set[str],
    terminated_orch_timestamps: Mapping[str, datetime],
    live_project_ids: set[str],
) -> list[str]:
    """Attribute an open PR to the right AO project(s) when multiple projects share a repo."""
    if len(candidate_project_ids) <= 1:
        return candidate_project_ids
    owners = pr_owners.get(pr_number)
    if owners:
        matched = [pid for pid in candidate_project_ids if pid in owners]
        if matched:
            return matched
    active_or_crashed = [
        pid
        for pid in candidate_project_ids
        if pid in active_worker_project_ids
        or (
            pid in terminated_orch_timestamps
            and (pr_updated_at - terminated_orch_timestamps[pid]).total_seconds()
            <= POST_CRASH_PR_GRACE_SECONDS
        )
    ]
    if active_or_crashed:
        return active_or_crashed
    live = [pid for pid in candidate_project_ids if pid in live_project_ids]
    if live:
        return live
    return candidate_project_ids


def _parse_gh_prs(
    payload: Any,
    project_ids: list[str],
    *,
    pr_owners: Mapping[int, set[str]] | None = None,
    active_worker_project_ids: set[str] | None = None,
    terminated_orch_timestamps: Mapping[str, datetime] | None = None,
    live_project_ids: set[str] | None = None,
) -> list[PrSnapshot] | str:
    if not isinstance(payload, list):
        return "gh pr list output is not a JSON array"

    owners_map = pr_owners or {}
    active_worker_set = active_worker_project_ids or set()
    terminated_orch_map = terminated_orch_timestamps or {}
    live_set = live_project_ids or set()
    snapshots: list[PrSnapshot] = []
    for item in payload:
        if not isinstance(item, dict):
            return "gh pr item is not an object"
        number = item.get("number")
        if isinstance(number, bool) or not isinstance(number, int):
            return "gh pr item missing integer 'number'"
        state = item.get("state")
        if not isinstance(state, str) or not state:
            return "gh pr item missing string 'state'"
        head_sha = item.get("headRefOid")
        if not isinstance(head_sha, str) or not head_sha:
            return "gh pr item missing string 'headRefOid'"
        updated_at_raw = item.get("updatedAt")
        if not isinstance(updated_at_raw, str):
            return "gh pr item missing string 'updatedAt'"
        try:
            updated_at = parse_utc_timestamp(updated_at_raw)
        except ValueError as exc:
            return f"gh pr item invalid 'updatedAt': {exc}"

        rollup = item.get("statusCheckRollup")
        if rollup is not None and not isinstance(rollup, list):
            return "gh pr item 'statusCheckRollup' must be a list or null"
        ci_state = reduce_ci_rollup(rollup)

        attributed = _attribute_pr_projects(
            number,
            updated_at,
            project_ids,
            owners_map,
            active_worker_set,
            terminated_orch_map,
            live_set,
        )
        for project_id in attributed:
            snapshots.append(
                PrSnapshot(
                    project_id=project_id,
                    number=number,
                    state=state,
                    head_sha=head_sha,
                    ci_state=ci_state,
                    updated_at=updated_at,
                )
            )
    return snapshots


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


@dataclass(frozen=True, slots=True)
class TranscriptRead:
    """What one `ao session get` tells us: turns plus the newest durable entry."""

    last_turn: TurnSnapshot | None
    open_turn: TurnSnapshot | None
    progress: ProgressSnapshot | None
    failed_turns: tuple[TurnSnapshot, ...] = ()
    progress_readable: bool = True
    progress_covers_turn: bool = True
    completed_turns: tuple[TurnSnapshot, ...] = ()


def _parse_progress(payload: Any) -> tuple[ProgressSnapshot | None, bool]:
    """Return the newest output the harness produced, and whether we could look.

    "No readable output" and "no output" lead to different notices: the first is
    silence of ours, the second the worker's. Only a readable window with either
    no entry or a dated one justifies a claim about the worker.
    """
    if not isinstance(payload, dict):
        return None, False
    transcript = payload.get("transcript")
    if not isinstance(transcript, dict):
        return None, False
    raw_entries = transcript.get("entries")
    if not isinstance(raw_entries, list):
        return None, False

    newest_at: datetime | None = None
    newest_entry: Mapping[str, Any] | None = None
    newest_sequence: int | None = None
    undated_sequences: list[int] = []
    undated_unordered = False
    for item in raw_entries:
        if not isinstance(item, Mapping):
            continue
        if _is_model_input(item):
            continue
        sequence = _entry_sequence(item)
        raw_at = item.get("createdAt")
        entry_at: datetime | None = None
        if isinstance(raw_at, str) and raw_at:
            try:
                entry_at = parse_utc_timestamp(raw_at)
            except ValueError:
                entry_at = None
        if entry_at is None:
            if sequence is None:
                undated_unordered = True
            else:
                undated_sequences.append(sequence)
            continue
        if newest_at is None or entry_at > newest_at:
            newest_at = entry_at
            newest_entry = item
            newest_sequence = sequence

    if newest_at is None or newest_entry is None:
        # Output exists but carries no usable date: we cannot claim the worker is
        # silent, only that we cannot tell.
        return None, not (undated_sequences or undated_unordered)

    # An entry we cannot date may still be the newest output. Its sequence settles
    # that: anything past the dated entry we found means we cannot time the window,
    # and without a sequence on the dated entry we cannot prove the order at all.
    if undated_unordered:
        return None, False
    if undated_sequences:
        if newest_sequence is None or max(undated_sequences) > newest_sequence:
            return None, False

    raw_turn_id = newest_entry.get("turnId")
    turn_id = raw_turn_id if isinstance(raw_turn_id, str) and raw_turn_id else None
    return (
        ProgressSnapshot(
            last_entry_at=newest_at,
            last_step=_describe_entry(newest_entry),
            turn_id=turn_id,
        ),
        True,
    )


def _entry_sequence(entry: Mapping[str, Any]) -> int | None:
    """Return the transcript sequence AO assigns to an entry, when it is readable."""
    raw = entry.get("sequence")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdecimal():
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _is_model_input(entry: Mapping[str, Any]) -> bool:
    """Return True for an entry that carries a prompt into the session."""
    if entry.get("role") == "user":
        return True
    return entry.get("origin") in ("human", "automation")


def _describe_entry(entry: Mapping[str, Any]) -> str:
    """Name the last step in plain words for the coordinator's alert."""
    kind = entry.get("activityKind") or entry.get("kind")
    label = kind if isinstance(kind, str) and kind else "entrada"
    summary = entry.get("summary")
    if not isinstance(summary, str):
        summary = entry.get("text")
    detail = " ".join(summary.split()) if isinstance(summary, str) else ""
    if not detail:
        return label
    return f"{label}: {detail[:120]}"


@dataclass(frozen=True, slots=True)
class ParsedTurns:
    """Turns worth acting on, each with the order the coordinator reasons about."""

    last_finished: TurnSnapshot | None
    running: TurnSnapshot | None
    failed: tuple[TurnSnapshot, ...]
    completed: tuple[TurnSnapshot, ...] = ()


def _parse_turns(payload: Any) -> ParsedTurns | str:
    """Pick the newest finished and running turns, and retain all failures and completions."""
    if not isinstance(payload, dict):
        return "session get payload is not a JSON object"
    transcript = payload.get("transcript")
    if not isinstance(transcript, dict):
        return "session get payload is missing the 'transcript' object"
    if "turns" not in transcript or transcript.get("turns") is None:
        return ParsedTurns(last_finished=None, running=None, failed=())
    raw_turns = transcript.get("turns")
    if not isinstance(raw_turns, list):
        return "field 'turns' must be a list"

    finished: list[TurnSnapshot] = []
    running: list[TurnSnapshot] = []
    unknown_positions: list[datetime] = []
    unorderable_unknown = False
    for item in raw_turns:
        if not isinstance(item, dict):
            return "turn item is not an object"
        turn_id = item.get("id")
        if not isinstance(turn_id, str) or not turn_id:
            return "turn item missing string 'id'"
        state = item.get("state")
        if not isinstance(state, str) or state not in VALID_TURN_STATES:
            unknown_raw = item.get("requestedAt") or item.get("startedAt")
            if isinstance(unknown_raw, str) and unknown_raw:
                try:
                    unknown_positions.append(parse_utc_timestamp(unknown_raw))
                except ValueError:
                    unorderable_unknown = True
            else:
                unorderable_unknown = True
            continue
        if state in _RUNNING_TURN_STATES:
            # A running turn is timed from when it started, not when it was asked
            # for: the real successor was requested at 00:49:25Z and started at
            # 01:03:06Z, and using the request time hides 14 minutes of silence.
            started_raw = item.get("startedAt") or item.get("requestedAt")
        else:
            started_raw = item.get("requestedAt") or item.get("startedAt")
        if not isinstance(started_raw, str) or not started_raw:
            if state in _FINISHED_TURN_STATES:
                return "finished turn missing 'requestedAt'"
            # An undated in-flight turn cannot place itself on the timeline. Skip it
            # rather than abort the tick: one bad turn must not stop the whole cycle.
            continue
        try:
            started_at = parse_utc_timestamp(started_raw)
        except ValueError as exc:
            if state in _FINISHED_TURN_STATES:
                return f"turn invalid 'requestedAt': {exc}"
            # Same for an in-flight turn with a date we cannot read: the tick keeps
            # running for every other project.
            continue
        completed_at: datetime | None = None
        completed_raw = item.get("completedAt")
        if isinstance(completed_raw, str) and completed_raw:
            try:
                completed_at = parse_utc_timestamp(completed_raw)
            except ValueError as exc:
                if state in _FINISHED_TURN_STATES:
                    return f"turn invalid 'completedAt': {exc}"
                completed_at = None
        raw_error = item.get("errorMessage")
        if raw_error is not None and not isinstance(raw_error, str):
            return "turn 'errorMessage' must be a string or null"
        snapshot = TurnSnapshot(
            id=turn_id,
            state=state,  # type: ignore[arg-type]
            started_at=started_at,
            completed_at=completed_at,
            error=raw_error or None,
        )
        if state in _FINISHED_TURN_STATES:
            finished.append(snapshot)
        elif state in _RUNNING_TURN_STATES:
            running.append(snapshot)

    newest_finished: TurnSnapshot | None = None
    if finished:
        if unorderable_unknown:
            newest_finished = None
        else:
            newest_finished = max(finished, key=lambda turn: (turn.started_at, turn.id))
            if unknown_positions and max(unknown_positions) >= newest_finished.started_at:
                newest_finished = None

    newest_running: TurnSnapshot | None = None
    if running:
        if unorderable_unknown:
            newest_running = None
        else:
            newest_running = max(running, key=lambda turn: (turn.started_at, turn.id))
            if unknown_positions and max(unknown_positions) >= newest_running.started_at:
                newest_running = None

    failed = tuple(
        sorted(
            (turn for turn in finished if turn.state == "failed"),
            key=lambda turn: (turn.started_at, turn.id),
            reverse=True,
        )
    )
    return ParsedTurns(
        last_finished=newest_finished,
        running=newest_running,
        failed=failed,
        completed=tuple(turn for turn in finished if turn.state == "completed"),
    )


def _window_covers_turn(payload: Mapping[str, Any], open_turn: TurnSnapshot | None) -> bool:
    """Return True when the window reaches back to the open turn's first instant.

    The notice may only claim "no output since the turn started" when this is True.
    The window counts messages, not entries, so it can start after the turn did.
    """
    if open_turn is None:
        return True
    transcript = payload.get("transcript")
    if not isinstance(transcript, Mapping):
        return False
    has_more = transcript.get("hasMoreBefore")
    if has_more is False:
        return True
    # A missing flag is drift, not proof that the window reached the beginning.
    raw_entries = transcript.get("entries")
    if not isinstance(raw_entries, list):
        return False
    earliest: datetime | None = None
    for item in raw_entries:
        if not isinstance(item, Mapping):
            continue
        raw_at = item.get("createdAt")
        if not isinstance(raw_at, str) or not raw_at:
            continue
        try:
            entry_at = parse_utc_timestamp(raw_at)
        except ValueError:
            continue
        if earliest is None or entry_at < earliest:
            earliest = entry_at
    if earliest is None:
        return False
    return earliest <= open_turn.started_at


def _quota_error_lost_its_middle(parsed: ParsedTurns) -> bool:
    """Return True when a failed turn's error came back elided by the CLI cap."""
    for turn in (*parsed.failed,):
        if isinstance(turn.error, str) and _TRUNCATED_FIELD_RE.search(turn.error):
            return True
    return False


def _read_transcript(
    resolved_ao: str,
    session: SessionSnapshot,
    *,
    runner: CommandRunner,
    ao_timeout: float,
    ao_version: str,
) -> TranscriptRead | None | DaemonOffline | CliContractError:
    """Read the newest transcript window: turns plus the newest entry that dates it.

    AO 0.15.3 omits `turns` when the requested entry window does not cross a turn
    boundary. That is not a contract error: retry once with a wider window, then
    keep the turns unknown while still using the entries of the widest window.
    """
    windows = (TURN_TRANSCRIPT_ENTRIES, TURN_TRANSCRIPT_RETRY_ENTRIES)
    progress: ProgressSnapshot | None = None
    progress_readable = True

    def contract(detail: str) -> CliContractError:
        return CliContractError(
            ao_version=ao_version,
            command=turn_cmd,
            detail=detail,
            project_id=session.project_id,
            session_id=session.id,
        )

    for window in windows:
        turn_cmd = (
            f"ao session get {session.id} --transcript {window} "
            f"--cap {TURN_TRANSCRIPT_CAP} --json"
        )
        turn_res = run_guarded(
            runner,
            [
                resolved_ao,
                "session",
                "get",
                session.id,
                "--transcript",
                str(window),
                "--cap",
                str(TURN_TRANSCRIPT_CAP),
                "--json",
            ],
            ao_timeout,
            scope="read",
        )
        if turn_res.returncode != 0:
            if _is_daemon_unreachable(turn_res):
                return DaemonOffline(reason=_format_cmd_error(turn_res))
            combined = f"{turn_res.stderr}\n{turn_res.stdout}".lower()
            if any(marker in combined for marker in _NO_TRANSCRIPT_MARKERS):
                return None
            return contract(_format_cmd_error(turn_res))
        turn_payload, json_err = _parse_json(turn_res.stdout)
        if json_err is not None:
            return contract(json_err)
        if not isinstance(turn_payload, dict):
            return contract("session get payload is not a JSON object")
        transcript = turn_payload.get("transcript")
        if not isinstance(transcript, dict):
            return contract("session get payload is missing the 'transcript' object")
        parsed_progress, entries_readable = _parse_progress(turn_payload)
        if not entries_readable:
            progress_readable = False
        elif parsed_progress is not None:
            progress = parsed_progress
        if "turns" not in transcript or transcript.get("turns") is None:
            continue
        parsed_turns = _parse_turns(turn_payload)
        if isinstance(parsed_turns, str):
            return contract(parsed_turns)
        if _quota_error_lost_its_middle(parsed_turns):
            # The cap elided the one field the quota wait needs. Re-read the same
            # window with no cap: only the number changes, the read stays the same.
            full_res = run_guarded(
                runner,
                [
                    resolved_ao,
                    "session",
                    "get",
                    session.id,
                    "--transcript",
                    str(window),
                    "--cap",
                    str(TURN_TRANSCRIPT_FULL_CAP),
                    "--json",
                ],
                ao_timeout,
                scope="read",
            )
            if full_res.returncode == 0:
                full_payload, full_err = _parse_json(full_res.stdout)
                if full_err is None and isinstance(full_payload, dict):
                    full_turns = _parse_turns(full_payload)
                    if not isinstance(full_turns, str):
                        full_progress, full_readable = _parse_progress(full_payload)
                        parsed_turns = full_turns
                        turn_payload = full_payload
                        if full_readable and full_progress is not None:
                            progress = full_progress
                            progress_readable = True
        return TranscriptRead(
            last_turn=parsed_turns.last_finished,
            open_turn=parsed_turns.running,
            progress=progress,
            failed_turns=parsed_turns.failed,
            completed_turns=parsed_turns.completed,
            progress_readable=progress_readable,
            progress_covers_turn=_window_covers_turn(turn_payload, parsed_turns.running),
        )
    return TranscriptRead(
        last_turn=None,
        open_turn=None,
        progress=progress,
        progress_readable=progress_readable,
    )


def read_foto(
    *,
    machine: str | None = None,
    runner: CommandRunner = run_subprocess,
    ao_bin: str | None = None,
    gh_bin: str | None = None,
    repo_cache_path: Path | str | None = None,
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
    ao_timeout: float = DEFAULT_AO_TIMEOUT,
    gh_timeout: float = DEFAULT_GH_TIMEOUT,
    now: Callable[[], datetime] | None = None,
) -> ReadOutcome:
    """Take a read-only Foto snapshot from Agent Orchestrator and GitHub."""
    resolved_ao = ao_bin if ao_bin is not None else resolve_ao_binary()
    if not resolved_ao:
        return DaemonOffline(reason="ao binary not found")

    captured_at = (now() if now is not None else datetime.now(timezone.utc)).astimezone(
        timezone.utc
    )
    machine_name = machine if machine is not None else socket.gethostname()

    ao_version_cache: str | None = None

    def get_ao_version() -> str:
        nonlocal ao_version_cache
        if ao_version_cache is None:
            ao_version_cache = _read_ao_version(resolved_ao, runner, ao_timeout)
        return ao_version_cache

    # 1. Check AO daemon health via `ao status --json`
    status_cmd = "ao status --json"
    status_res = run_guarded(runner, [resolved_ao, "status", "--json"], ao_timeout, scope="read")
    if status_res.returncode != 0:
        if _is_daemon_unreachable(status_res) or status_res.returncode in (124, 126, 127):
            return DaemonOffline(reason=_format_cmd_error(status_res))
        return CliContractError(
            ao_version=get_ao_version(),
            command=status_cmd,
            detail=_format_cmd_error(status_res),
        )

    status_payload, json_err = _parse_json(status_res.stdout)

    if json_err is not None or not isinstance(status_payload, dict):
        return CliContractError(
            ao_version=get_ao_version(),
            command=status_cmd,
            detail=json_err or "status payload is not a JSON object",
        )

    daemon_state = status_payload.get("state")
    if not isinstance(daemon_state, str) or not daemon_state:
        return CliContractError(
            ao_version=get_ao_version(),
            command=status_cmd,
            detail="missing or invalid required field 'state'",
        )
    if daemon_state != "ready":
        return DaemonOffline(reason=f"daemon state is {daemon_state!r}")

    ao_version = get_ao_version()

    # 2. List AO projects and resolve each project's GitHub repo (with optional atomic cache)
    proj_ls_cmd = "ao project ls --json"
    proj_ls_res = run_guarded(
        runner, [resolved_ao, "project", "ls", "--json"], ao_timeout, scope="read"
    )
    if proj_ls_res.returncode != 0:
        if _is_daemon_unreachable(proj_ls_res):
            return DaemonOffline(reason=_format_cmd_error(proj_ls_res))
        return CliContractError(
            ao_version=ao_version,
            command=proj_ls_cmd,
            detail=_format_cmd_error(proj_ls_res),
        )

    proj_ls_payload, json_err = _parse_json(proj_ls_res.stdout)
    if json_err is not None or not isinstance(proj_ls_payload, dict):
        return CliContractError(
            ao_version=ao_version,
            command=proj_ls_cmd,
            detail=json_err or "project ls payload is not a JSON object",
        )

    if "projects" not in proj_ls_payload:
        return CliContractError(
            ao_version=ao_version,
            command=proj_ls_cmd,
            detail="missing required field 'projects'",
        )
    raw_projects = proj_ls_payload["projects"]
    if raw_projects is None:
        raw_projects = []
    elif not isinstance(raw_projects, list):
        return CliContractError(
            ao_version=ao_version,
            command=proj_ls_cmd,
            detail="invalid required field 'projects'",
        )

    cache_path = Path(repo_cache_path) if repo_cache_path is not None else None
    cache_entries: dict[str, tuple[str | None, datetime]] = (
        _load_repo_cache(cache_path) if cache_path is not None else {}
    )
    cache_dirty = False

    projects: list[ProjectInfo] = []
    for item in raw_projects:
        if not isinstance(item, dict):
            return CliContractError(
                ao_version=ao_version,
                command=proj_ls_cmd,
                detail="project item is not an object",
            )
        project_id = item.get("id")
        if not isinstance(project_id, str) or not project_id.strip() or project_id.startswith("-"):
            return CliContractError(
                ao_version=ao_version,
                command=proj_ls_cmd,
                detail=f"project item has invalid 'id': {project_id!r}",
            )

        cached = cache_entries.get(project_id)
        if cached is not None:
            cached_repo, cached_at = cached
            age = (captured_at - cached_at).total_seconds()
            if 0.0 <= age <= cache_ttl_seconds:
                projects.append(ProjectInfo(id=project_id, github_repo=cached_repo))
                continue

        proj_get_cmd = f"ao project get {project_id} --json"
        proj_get_res = run_guarded(
            runner,
            [resolved_ao, "project", "get", project_id, "--json"],
            ao_timeout,
            scope="read",
        )
        if proj_get_res.returncode != 0:
            if _is_daemon_unreachable(proj_get_res):
                return DaemonOffline(reason=_format_cmd_error(proj_get_res))
            return CliContractError(
                ao_version=ao_version,
                command=proj_get_cmd,
                detail=_format_cmd_error(proj_get_res),
                project_id=project_id,
            )

        proj_get_payload, json_err = _parse_json(proj_get_res.stdout)
        if json_err is not None or not isinstance(proj_get_payload, dict):
            return CliContractError(
                ao_version=ao_version,
                command=proj_get_cmd,
                detail=json_err or "project get payload is not a JSON object",
                project_id=project_id,
            )
        project_obj = proj_get_payload.get("project")
        if not isinstance(project_obj, dict):
            return CliContractError(
                ao_version=ao_version,
                command=proj_get_cmd,
                detail="missing or invalid required field 'project'",
                project_id=project_id,
            )
        if not isinstance(project_obj.get("id"), str) or not project_obj["id"]:
            return CliContractError(
                ao_version=ao_version,
                command=proj_get_cmd,
                detail="project object missing string 'id'",
                project_id=project_id,
            )
        repo_raw = project_obj.get("repo")
        if repo_raw is not None and not isinstance(repo_raw, str):
            return CliContractError(
                ao_version=ao_version,
                command=proj_get_cmd,
                detail="project object 'repo' must be string or null",
                project_id=project_id,
            )

        github_repo = parse_github_repo(repo_raw)
        projects.append(ProjectInfo(id=project_id, github_repo=github_repo))
        if cache_path is not None:
            cache_entries[project_id] = (github_repo, captured_at)
            cache_dirty = True

    if cache_path is not None and cache_dirty:
        _save_repo_cache(cache_path, cache_entries)

    # 3. List all sessions including terminated
    sess_ls_cmd = "ao session ls -a --include-terminated --json"
    sess_ls_res = run_guarded(
        runner,
        [resolved_ao, "session", "ls", "-a", "--include-terminated", "--json"],
        ao_timeout,
        scope="read",
    )
    if sess_ls_res.returncode != 0:
        if _is_daemon_unreachable(sess_ls_res):
            return DaemonOffline(reason=_format_cmd_error(sess_ls_res))
        return CliContractError(
            ao_version=ao_version,
            command=sess_ls_cmd,
            detail=_format_cmd_error(sess_ls_res),
        )

    sess_payload, json_err = _parse_json(sess_ls_res.stdout)
    if json_err is not None or not isinstance(sess_payload, dict):
        return CliContractError(
            ao_version=ao_version,
            command=sess_ls_cmd,
            detail=json_err or "session ls payload is not a JSON object",
        )

    if "data" not in sess_payload:
        return CliContractError(
            ao_version=ao_version,
            command=sess_ls_cmd,
            detail="missing required field 'data'",
        )
    raw_sessions = sess_payload["data"]
    if raw_sessions is None:
        raw_sessions = []
    elif not isinstance(raw_sessions, list):
        return CliContractError(
            ao_version=ao_version,
            command=sess_ls_cmd,
            detail="invalid required field 'data'",
        )

    sessions: list[SessionSnapshot] = []

    def _known_identifier(value: Any) -> str | None:
        if isinstance(value, str) and value and not value.startswith("-"):
            return value
        return None

    for item in raw_sessions:
        parsed = parse_session_item(item)
        if isinstance(parsed, str):
            raw_pid = item.get("projectId") if isinstance(item, dict) else None
            raw_sid = item.get("id") if isinstance(item, dict) else None
            return CliContractError(
                ao_version=ao_version,
                command=sess_ls_cmd,
                detail=parsed,
                project_id=_known_identifier(raw_pid),
                session_id=_known_identifier(raw_sid),
            )
        if parsed is None:
            continue
        sessions.append(parsed)

    # 4. Read the transcript of every live session: the last finished turn, the open
    #    turn, and the newest durable entry. AO's activity flag alone cannot tell a
    #    working session from one that stopped producing output an hour ago.
    enriched_sessions: list[SessionSnapshot] = []
    for session in sessions:
        if session.is_terminated:
            enriched_sessions.append(session)
            continue
        transcript_read = _read_transcript(
            resolved_ao,
            session,
            runner=runner,
            ao_timeout=ao_timeout,
            ao_version=ao_version,
        )
        if isinstance(transcript_read, (DaemonOffline, CliContractError)):
            return transcript_read
        if transcript_read is None:
            enriched_sessions.append(session)
            continue
        enriched_sessions.append(
            replace(
                session,
                last_turn=transcript_read.last_turn,
                open_turn=transcript_read.open_turn,
                progress=transcript_read.progress,
                failed_turns=transcript_read.failed_turns,
                completed_turns=transcript_read.completed_turns,
                progress_readable=transcript_read.progress_readable,
                progress_covers_turn=transcript_read.progress_covers_turn,
            )
        )
    sessions = enriched_sessions

    # 5. Read the reports AO stored and never handed to the coordinator. Terminated
    #    sessions stay in: a worker can report and be terminated before the next tick.
    pending_reports, reports_error = _read_pending_reports(
        status_payload.get("dataDir"),
        session_ids=frozenset(s.id for s in sessions),
    )

    # 6. Read reviews for live non-terminated workers only
    reviews: list[ReviewSnapshot] = []
    for session in sessions:
        if session.role != "worker" or session.is_terminated:
            continue
        review_cmd = f"ao review ls {session.id} --json"
        review_res = run_guarded(
            runner,
            [resolved_ao, "review", "ls", session.id, "--json"],
            ao_timeout,
            scope="read",
        )
        if review_res.returncode != 0:
            if _is_daemon_unreachable(review_res):
                return DaemonOffline(reason=_format_cmd_error(review_res))
            return CliContractError(
                ao_version=ao_version,
                command=review_cmd,
                detail=_format_cmd_error(review_res),
                project_id=session.project_id,
                session_id=session.id,
            )
        review_payload, json_err = _parse_json(review_res.stdout)
        if json_err is not None:
            return CliContractError(
                ao_version=ao_version,
                command=review_cmd,
                detail=json_err,
                project_id=session.project_id,
                session_id=session.id,
            )
        parsed_reviews = _parse_review_list(review_payload, session)
        if isinstance(parsed_reviews, str):
            return CliContractError(
                ao_version=ao_version,
                command=review_cmd,
                detail=parsed_reviews,
                project_id=session.project_id,
                session_id=session.id,
            )
        reviews.extend(parsed_reviews)

    # 7. Query open PRs from GitHub for registered projects with a GitHub repo (deduplicated).
    # Include projects whose orchestrator was recently terminated so F4 can still see open PRs.
    live_project_ids = {s.project_id for s in sessions if not s.is_terminated}
    active_worker_project_ids = {
        s.project_id
        for s in sessions
        if s.role == "worker" and not s.is_terminated and s.status != "merged"
    }
    latest_term_orch_by_project: dict[str, datetime] = {}
    for session in sessions:
        if session.role == "orchestrator" and session.is_terminated:
            prev_ts = latest_term_orch_by_project.get(session.project_id)
            if prev_ts is None or session.updated_at > prev_ts:
                latest_term_orch_by_project[session.project_id] = session.updated_at
    live_orch_projects = {
        s.project_id
        for s in sessions
        if s.role == "orchestrator" and not s.is_terminated
    }
    terminated_orch_timestamps = {
        pid: term_at
        for pid, term_at in latest_term_orch_by_project.items()
        if pid not in live_orch_projects
    }
    pr_owners: dict[int, set[str]] = {}
    for session in sessions:
        for pr_num in session.pr_numbers:
            pr_owners.setdefault(pr_num, set()).add(session.project_id)
    for review in reviews:
        pr_owners.setdefault(review.pr_number, set()).add(review.project_id)

    repo_groups: dict[str, tuple[str, list[str]]] = {}
    for project in projects:
        if project.github_repo:
            repo_key = project.github_repo.lower()
            if repo_key not in repo_groups:
                repo_groups[repo_key] = (project.github_repo, [project.id])
            else:
                repo_groups[repo_key][1].append(project.id)

    open_prs: list[PrSnapshot] = []
    gh_errors: list[str] = []
    failed_gh_repos: set[str] = set()

    if repo_groups:
        resolved_gh = gh_bin if gh_bin is not None else resolve_gh_binary()
        if not resolved_gh:
            gh_errors.append("gh binary not found")
            failed_gh_repos.update(repo_groups.keys())
        else:
            for repo_key, (repo, project_ids) in repo_groups.items():
                gh_res = run_guarded(
                    runner,
                    [
                        resolved_gh,
                        "pr",
                        "list",
                        "--repo",
                        repo,
                        "--state",
                        "open",
                        "--limit",
                        str(GH_PR_LIST_LIMIT),
                        "--json",
                        "number,state,headRefOid,updatedAt,statusCheckRollup",
                    ],
                    gh_timeout,
                    scope="read",
                )
                if gh_res.returncode != 0:
                    gh_errors.append(
                        f"gh pr list failed for {repo}: {_format_cmd_error(gh_res)}"
                    )
                    failed_gh_repos.add(repo_key)
                    continue
                gh_payload, json_err = _parse_json(gh_res.stdout)
                if json_err is not None:
                    gh_errors.append(f"gh pr list invalid JSON for {repo}: {json_err}")
                    failed_gh_repos.add(repo_key)
                    continue
                if isinstance(gh_payload, list) and len(gh_payload) >= GH_PR_LIST_LIMIT:
                    # A full page may hide open PRs: reading it as complete would make the
                    # missing ones look closed. Keep the repo's previous PRs instead (B7).
                    gh_errors.append(
                        f"gh pr list returned the limit of {GH_PR_LIST_LIMIT} PRs for {repo}; "
                        "treated as unread"
                    )
                    failed_gh_repos.add(repo_key)
                    continue
                parsed_prs = _parse_gh_prs(
                    gh_payload,
                    project_ids,
                    pr_owners=pr_owners,
                    active_worker_project_ids=active_worker_project_ids,
                    terminated_orch_timestamps=terminated_orch_timestamps,
                    live_project_ids=live_project_ids,
                )
                if isinstance(parsed_prs, str):
                    gh_errors.append(f"gh pr list contract error for {repo}: {parsed_prs}")
                    failed_gh_repos.add(repo_key)
                    continue
                open_prs.extend(parsed_prs)

    return FotoOk(
        foto=Foto(
            schema_version=SCHEMA_VERSION,
            machine=machine_name,
            ao_version=ao_version,
            captured_at=captured_at,
            projects=tuple(projects),
            sessions=tuple(sessions),
            reviews=tuple(reviews),
            open_prs=tuple(open_prs),
            gh_errors=tuple(gh_errors),
            failed_gh_repos=tuple(sorted(failed_gh_repos)),
            pending_reports=pending_reports,
            reports_error=reports_error,
        )
    )
