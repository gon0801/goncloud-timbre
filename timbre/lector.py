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

from timbre.ao import (
    PROJECT_GET_CMD,
    PROJECT_LS_CMD,
    REVIEW_LS_CMD,
    SESSION_LS_CMD,
    STATUS_CMD,
    AoClient,
    AoError,
    AoFault,
    cmd_detail,
    parse_json,
)
from timbre.guard import (
    GH_PR_LIST_LIMIT,
    CmdResult,  # noqa: F401  (re-exported: callers and tests import it from here)
    CommandRunner,
    is_valid_github_repo,
    run_guarded,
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
    GapScope,
    PendingReport,
    ProjectInfo,
    PrSnapshot,
    ProgressSnapshot,
    ReadGap,
    ReadOutcome,
    ReviewSnapshot,
    SessionSnapshot,
    TurnSnapshot,
    format_utc_timestamp,
    parse_utc_timestamp,
)
from timbre.reports import _read_pending_reports
from timbre.store import atomic_write_json
from timbre.transcripts import TranscriptRead, _read_transcript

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
    # The cache predates the shared writer: production stored it with the root keys
    # sorted and every non-ASCII character escaped. Keep those bytes as they were.
    atomic_write_json(path, payload, sort_keys=True, ensure_ascii=True)


@dataclass(frozen=True, slots=True)
class UnknownRole:
    """A session item read whole whose role Timbre does not know: it is ignored."""

    session_id: str
    project_id: str
    role: str


def parse_session_item(item: Any) -> SessionSnapshot | UnknownRole | None | str:
    """One `ao session ls` item. A string is the reason the item cannot be read.

    An `activity` that is missing or unknown degrades to "unknown"; a role Timbre
    does not know comes back as `UnknownRole`, checked last so that an item that is
    also unreadable is reported as unreadable.
    """
    if not isinstance(item, dict):
        return "session item is not an object"

    required_str_keys = ("id", "role", "status", "lastActivityAt", "updatedAt")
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

    raw_activity = item.get("activity")
    if isinstance(raw_activity, str) and raw_activity in RAW_ACTIVITY_STATES:
        activity = raw_activity
        activity_detail = None
    else:
        activity = "unknown"
        activity_detail = raw_activity if isinstance(raw_activity, str) and raw_activity else None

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

    role = item["role"]
    if role not in VALID_SESSION_ROLES:
        return UnknownRole(session_id=session_id, project_id=project_id, role=role)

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




def read_project_object(client: AoClient, project_id: str) -> dict[str, Any] | AoError:
    """`ao project get <project> --json`: the `project` object, checked for an `id`."""
    payload = client.read(PROJECT_GET_CMD, [project_id], item_scoped=True, want_object=True)
    if isinstance(payload, AoError):
        return payload
    project_obj = payload.get("project")
    if not isinstance(project_obj, dict):
        return client.shape_error(
            PROJECT_GET_CMD, [project_id], "missing or invalid required field 'project'"
        )
    if not isinstance(project_obj.get("id"), str) or not project_obj["id"]:
        return client.shape_error(PROJECT_GET_CMD, [project_id], "project object missing string 'id'")
    return project_obj


def read_project(
    client: AoClient,
    project_id: str,
    *,
    attribute: bool = True,
) -> dict[str, Any] | DaemonOffline | CliContractError:
    """`read_project_object`, with a failure turned into what stops the caller.

    `attribute` names the project on a contract error.
    """
    project_obj = read_project_object(client, project_id)
    if isinstance(project_obj, AoError):
        ids = {"project_id": project_id} if attribute else {}
        return client.stop(project_obj, **ids)
    return project_obj

def read_foto(
    *,
    machine: str | None = None,
    runner: CommandRunner | None = None,
    ao_bin: str | None = None,
    gh_bin: str | None = None,
    repo_cache_path: Path | str | None = None,
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
    ao_timeout: float = DEFAULT_AO_TIMEOUT,
    gh_timeout: float = DEFAULT_GH_TIMEOUT,
    now: Callable[[], datetime] | None = None,
) -> ReadOutcome:
    """Take a read-only Foto snapshot from Agent Orchestrator and GitHub.

    A global read (`ao status`, `ao project ls`, the `ao session ls` envelope) that
    fails stops the tick. A per-project read (`ao project get`, `ao session get`,
    `ao review ls`, one `session ls` item) that fails leaves a `PROJECT` gap on
    that project instead, and the read goes on with the others; only OFFLINE, or the
    `TRANSIENT_ITEM_LIMIT`-th transient item read, stops it (plan §3.4).
    """
    resolved_ao = ao_bin if ao_bin is not None else resolve_ao_binary()
    if not resolved_ao:
        return DaemonOffline(reason="ao binary not found")

    captured_at = (now() if now is not None else datetime.now(timezone.utc)).astimezone(
        timezone.utc
    )
    machine_name = machine if machine is not None else socket.gethostname()
    client = AoClient(runner, resolved_ao, ao_timeout)

    # 1. Check AO daemon health via `ao status --json`
    status_payload = client.read(STATUS_CMD, want_object=True)
    if isinstance(status_payload, AoError):
        return client.stop(status_payload)
    daemon_state = status_payload.get("state")
    if not isinstance(daemon_state, str) or not daemon_state:
        return client.contract(STATUS_CMD, (), "missing or invalid required field 'state'")
    if daemon_state != "ready":
        return DaemonOffline(reason=f"daemon state is {daemon_state!r}")

    ao_version = client.version

    # 2. List AO projects and resolve each project's GitHub repo (with optional atomic cache)
    proj_ls_payload = client.read(PROJECT_LS_CMD, want_object=True)
    if isinstance(proj_ls_payload, AoError):
        return client.stop(proj_ls_payload)
    if "projects" not in proj_ls_payload:
        return client.contract(PROJECT_LS_CMD, (), "missing required field 'projects'")
    raw_projects = proj_ls_payload["projects"]
    if raw_projects is None:
        raw_projects = []
    elif not isinstance(raw_projects, list):
        return client.contract(PROJECT_LS_CMD, (), "invalid required field 'projects'")

    cache_path = Path(repo_cache_path) if repo_cache_path is not None else None
    cache_entries: dict[str, tuple[str | None, datetime]] = (
        _load_repo_cache(cache_path) if cache_path is not None else {}
    )
    cache_dirty = False
    gaps: list[ReadGap] = []

    def leave_gap(err: AoError, project_id: str, session_id: str | None = None) -> DaemonOffline | None:
        """Record a failed per-project read; OFFLINE still stops the whole read."""
        if err.fault is AoFault.OFFLINE:
            return DaemonOffline(reason=err.detail)
        gaps.append(
            ReadGap(
                scope=GapScope.PROJECT,
                command=err.command,
                fault=err.fault.value,
                detail=err.detail,
                project_ids=(project_id,),
                session_id=session_id,
            )
        )
        return None

    projects: list[ProjectInfo] = []
    for item in raw_projects:
        if not isinstance(item, dict):
            return client.contract(PROJECT_LS_CMD, (), "project item is not an object")
        project_id = item.get("id")
        if not isinstance(project_id, str) or not project_id.strip() or project_id.startswith("-"):
            return client.contract(
                PROJECT_LS_CMD, (), f"project item has invalid 'id': {project_id!r}"
            )

        cached = cache_entries.get(project_id)
        if cached is not None:
            cached_repo, cached_at = cached
            age = (captured_at - cached_at).total_seconds()
            if 0.0 <= age <= cache_ttl_seconds:
                projects.append(ProjectInfo(id=project_id, github_repo=cached_repo))
                continue

        project_obj = read_project_object(client, project_id)
        if isinstance(project_obj, dict):
            repo_raw = project_obj.get("repo")
            if repo_raw is not None and not isinstance(repo_raw, str):
                project_obj = client.shape_error(
                    PROJECT_GET_CMD, [project_id], "project object 'repo' must be string or null"
                )
        if isinstance(project_obj, AoError):
            stop = leave_gap(project_obj, project_id)
            if stop is not None:
                return stop
            # The project stays listed with the repo it last had, so a repo it shares
            # with another project is still split between both.
            stale_repo = cached[0] if cached is not None else None
            projects.append(ProjectInfo(id=project_id, github_repo=stale_repo))
            continue

        github_repo = parse_github_repo(repo_raw)
        projects.append(ProjectInfo(id=project_id, github_repo=github_repo))
        if cache_path is not None:
            cache_entries[project_id] = (github_repo, captured_at)
            cache_dirty = True

    if cache_path is not None and cache_dirty:
        _save_repo_cache(cache_path, cache_entries)

    # 3. List all sessions including terminated
    sess_payload = client.read(SESSION_LS_CMD, want_object=True)
    if isinstance(sess_payload, AoError):
        return client.stop(sess_payload)
    if "data" not in sess_payload:
        return client.contract(SESSION_LS_CMD, (), "missing required field 'data'")
    raw_sessions = sess_payload["data"]
    if raw_sessions is None:
        raw_sessions = []
    elif not isinstance(raw_sessions, list):
        return client.contract(SESSION_LS_CMD, (), "invalid required field 'data'")

    sessions: list[SessionSnapshot] = []

    def _known_identifier(value: Any) -> str | None:
        if isinstance(value, str) and value.strip() and not value.startswith("-"):
            return value
        return None

    for item in raw_sessions:
        parsed = parse_session_item(item)
        if isinstance(parsed, UnknownRole):
            # The role is new to Timbre: the session is ignored, its project is read.
            gaps.append(
                ReadGap(
                    scope=GapScope.ITEM,
                    command=f"{SESSION_LS_CMD} role={parsed.role}",
                    fault=AoFault.CONTRACT.value,
                    detail=f"unsupported session role {parsed.role!r}",
                    project_ids=(parsed.project_id,) if parsed.project_id else (),
                    session_id=parsed.session_id,
                )
            )
            continue
        if isinstance(parsed, str):
            # An item that cannot be read freezes its project; without a readable
            # project there is nothing to freeze, and the item is only ignored.
            raw_pid = _known_identifier(item.get("projectId") if isinstance(item, dict) else None)
            raw_sid = _known_identifier(item.get("id") if isinstance(item, dict) else None)
            gaps.append(
                ReadGap(
                    scope=GapScope.PROJECT if raw_pid else GapScope.ITEM,
                    command=SESSION_LS_CMD,
                    fault=AoFault.CONTRACT.value,
                    detail=parsed,
                    project_ids=(raw_pid,) if raw_pid else (),
                    session_id=raw_sid,
                )
            )
            continue
        if parsed is None:
            continue
        sessions.append(parsed)

    # 4. Read the transcript of every live session: the last finished turn, the open
    #    turn, and the newest durable entry. AO's activity flag alone cannot tell a
    #    working session from one that stopped producing output an hour ago.
    #    A session of a project that already has a gap is not read: the project is
    #    not processed this tick, and every read costs time and transient budget.
    #    A session whose read fails stays in the Foto, with its gap.
    enriched_sessions: list[SessionSnapshot] = []
    for session in sessions:
        if session.is_terminated or session.project_id in _gap_projects(gaps):
            enriched_sessions.append(session)
            continue
        transcript_read = _read_transcript(client, session)
        if isinstance(transcript_read, AoError):
            stop = leave_gap(transcript_read, session.project_id, session.id)
            if stop is not None:
                return stop
            enriched_sessions.append(session)
            continue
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
        if session.project_id in _gap_projects(gaps):
            continue
        review_payload = client.read(REVIEW_LS_CMD, [session.id], item_scoped=True)
        if not isinstance(review_payload, AoError):
            parsed_reviews = _parse_review_list(review_payload, session)
            if not isinstance(parsed_reviews, str):
                reviews.extend(parsed_reviews)
                continue
            review_payload = client.shape_error(REVIEW_LS_CMD, [session.id], parsed_reviews)
        stop = leave_gap(review_payload, session.project_id, session.id)
        if stop is not None:
            return stop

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
                    gh_errors.append(f"gh pr list failed for {repo}: {cmd_detail(gh_res)}")
                    failed_gh_repos.add(repo_key)
                    continue
                gh_payload, json_err = parse_json(gh_res.stdout)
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
            gaps=tuple(gaps),
        )
    )


def _gap_projects(gaps: list[ReadGap]) -> frozenset[str]:
    return frozenset(pid for gap in gaps if gap.scope is GapScope.PROJECT for pid in gap.project_ids)
