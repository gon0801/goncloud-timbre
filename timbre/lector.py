"""Read-only collector for Agent Orchestrator and GitHub PR state."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import ntpath
import os
from pathlib import Path
import re
import shutil
import socket
import sys
from typing import Any

from timbre.ao import (
    AO_READ_TIMEOUT_SECONDS,
    PROJECT_GET_CMD,
    PROJECT_LS_CMD,
    REVIEW_LS_CMD,
    SESSION_LS_CMD,
    AoClient,
    AoError,
    AoFault,
    GhClient,
    read_ready_status,
)
from timbre.guard import CommandRunner, is_valid_github_repo
from timbre.models import (
    SCHEMA_VERSION,
    RAW_ACTIVITY_STATES,
    normalize_review_status,
    VALID_SESSION_ROLES,
    CliContractError,
    DaemonOffline,
    Foto,
    FotoOk,
    GapScope,
    ProjectInfo,
    ReadGap,
    ReadOutcome,
    ReviewSnapshot,
    SessionSnapshot,
    format_utc_timestamp,
    parse_utc_timestamp,
)
from timbre.prs import PrOwnership, PrSnapshot, parse_gh_prs
from timbre.reports import _read_pending_reports
from timbre.store import atomic_write_json
from timbre.transcripts import _read_transcript

MACOS_AO_FALLBACK = "/Applications/Agent Orchestrator.app/Contents/Resources/daemon/ao"
WINDOWS_GH_FALLBACK = r"C:\Program Files\GitHub CLI\gh.exe"
REPO_CACHE_VERSION = 1
DEFAULT_CACHE_TTL_SECONDS = 900.0
DEFAULT_GH_TIMEOUT = 15.0
# What a read says when this machine has no `ao` at all: the tick stops, nothing is marked.
AO_BINARY_MISSING_REASON = "ao binary not found"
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

def _first_binary(
    override_key: str,
    name: str,
    candidates: list[str],
    *,
    env: Mapping[str, str] | None,
    which: Callable[[str], str | None] | None,
    exists: Callable[[str], bool] | None,
    windows: bool,
) -> str | None:
    """The override, else the binary on PATH, else the first candidate that exists.

    Only a hit the guard can run counts: no extension or `.exe`. A `.cmd`/`.bat`
    shim runs through cmd.exe, which would read `&`, `|` and `%` inside a message,
    so the guard refuses it. On 2026-12-08 an `ao.cmd` added to the PC's PATH
    stopped every tick until the real `ao.exe` was used.
    """
    active_env = os.environ if env is None else env
    active_which = shutil.which if which is None else which
    active_exists = os.path.isfile if exists is None else exists
    override = active_env.get(override_key, "").strip()
    if override:
        return override
    for query in (name, f"{name}.exe") if windows else (name,):
        on_path = active_which(query)
        if on_path and ntpath.splitext(on_path)[1].lower() in {"", ".exe"}:
            return on_path
    return next((candidate for candidate in candidates if active_exists(candidate)), None)


def resolve_ao_binary(
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    platform: str | None = None,
    exists: Callable[[str], bool] | None = None,
) -> str | None:
    """Resolve the Agent Orchestrator CLI binary path."""
    active_env = os.environ if env is None else env
    active_platform = sys.platform if platform is None else platform
    candidates: list[str] = []
    if active_platform == "darwin":
        candidates.append(MACOS_AO_FALLBACK)
    elif active_platform.startswith("win"):
        local_app_data = active_env.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            candidates.append(
                ntpath.join(
                    local_app_data, "Programs", "agent-orchestrator", "resources", "daemon", "ao.exe"
                )
            )
    return _first_binary(
        "TIMBRE_AO_BIN", "ao",
        candidates,
        env=env,
        which=which,
        exists=exists,
        windows=active_platform.startswith("win"),
    )


def resolve_ao(ao_bin: str | None) -> str | None:
    """The binary the caller named, else the one this machine has, else None."""
    return ao_bin if ao_bin is not None else resolve_ao_binary()


def missing_ao_binary(ao_bin: str | None) -> DaemonOffline | None:
    """The one answer for a machine without `ao`: the read stops and nothing is marked."""
    return None if ao_bin else DaemonOffline(reason=AO_BINARY_MISSING_REASON)


def ao_client(
    runner: CommandRunner | None,
    ao_bin: str | None,
) -> AoClient | DaemonOffline:
    """The one AO client of a read, or why it cannot start.

    The missing binary is found here, at read time, never in `TickEnv.build`: a
    rehearsal over a stored Foto runs with no `ao` installed, and a tick's early phase
    still needs a client (plan §4, PR6).
    """
    resolved = resolve_ao(ao_bin)
    if resolved is None:
        return DaemonOffline(reason=AO_BINARY_MISSING_REASON)
    return AoClient(runner, resolved, AO_READ_TIMEOUT_SECONDS)


def resolve_gh_binary(
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    platform: str | None = None,
    exists: Callable[[str], bool] | None = None,
) -> str | None:
    """Resolve the GitHub CLI binary path."""
    active_env = os.environ if env is None else env
    active_platform = sys.platform if platform is None else platform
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
            ["/opt/homebrew/bin/gh", os.path.join(home, ".local", "bin", "gh"), "/usr/local/bin/gh"]
        )
    return _first_binary(
        "TIMBRE_GH_BIN", "gh",
        candidates,
        env=env,
        which=which,
        exists=exists,
        windows=active_platform.startswith("win"),
    )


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


class _ReadStop(Exception):
    """A read that stops the tick; `read_foto` returns the outcome it carries."""

    def __init__(self, outcome: DaemonOffline | CliContractError) -> None:
        super().__init__(
            outcome.reason if isinstance(outcome, DaemonOffline) else outcome.detail
        )
        self.outcome = outcome


@dataclass
class _FotoReader:
    """One read of AO and GitHub, one method per step.

    A step that cannot go on raises `_ReadStop`; `read_foto` turns it into the
    outcome production returns. A per-project failure is recorded as a gap and the
    step goes on, except for OFFLINE, which stops the read.
    """

    client: AoClient
    machine: str | None
    gh_bin: str | None
    repo_cache_path: Path | str | None
    cache_ttl_seconds: float
    gh_timeout: float
    now: Callable[[], datetime] | None

    def __post_init__(self) -> None:
        self.captured_at = (
            self.now() if self.now is not None else datetime.now(timezone.utc)
        ).astimezone(timezone.utc)
        self.machine_name = self.machine if self.machine is not None else socket.gethostname()
        self.gaps: list[ReadGap] = []
        # The projects a gap froze: their sessions and reviews are not read again.
        self.unread: set[str] = set()
        self.cache_path: Path | None = None
        self.cache_entries: dict[str, tuple[str | None, datetime]] = {}
        self.cache_dirty = False

    def read(self) -> ReadOutcome:
        status = self._daemon_status()
        ao_version = self.client.version
        projects = self._projects()
        sessions = self._transcripts(self._sessions())
        pending_reports, reports_error = _read_pending_reports(
            status.get("dataDir"),
            session_ids=frozenset(s.id for s in sessions),
        )
        reviews = self._reviews(sessions)
        open_prs, gh_errors, failed_gh_repos = self._open_prs(projects, sessions, reviews)
        return FotoOk(
            foto=Foto(
                schema_version=SCHEMA_VERSION,
                machine=self.machine_name,
                ao_version=ao_version,
                captured_at=self.captured_at,
                projects=tuple(projects),
                sessions=tuple(sessions),
                reviews=tuple(reviews),
                open_prs=tuple(open_prs),
                gh_errors=tuple(gh_errors),
                failed_gh_repos=tuple(sorted(failed_gh_repos)),
                pending_reports=pending_reports,
                reports_error=reports_error,
                gaps=tuple(self.gaps),
            )
        )

    def _daemon_status(self) -> dict[str, Any]:
        status = read_ready_status(self.client)
        if isinstance(status, (DaemonOffline, CliContractError)):
            raise _ReadStop(status)
        return status

    def _projects(self) -> list[ProjectInfo]:
        payload = self.client.read(PROJECT_LS_CMD, want_object=True)
        if isinstance(payload, AoError):
            raise _ReadStop(self.client.stop(payload))
        raw_projects = self._listed(payload, "projects", PROJECT_LS_CMD)
        self.cache_path = (
            Path(self.repo_cache_path) if self.repo_cache_path is not None else None
        )
        self.cache_entries = (
            _load_repo_cache(self.cache_path) if self.cache_path is not None else {}
        )
        projects = [self._project(item) for item in raw_projects]
        if self.cache_path is not None and self.cache_dirty:
            _save_repo_cache(self.cache_path, self.cache_entries)
        return projects

    def _project(self, item: Any) -> ProjectInfo:
        if not isinstance(item, dict):
            raise self._contract(PROJECT_LS_CMD, (), "project item is not an object")
        project_id = item.get("id")
        if (
            not isinstance(project_id, str)
            or not project_id.strip()
            or project_id.startswith("-")
        ):
            raise self._contract(
                PROJECT_LS_CMD, (), f"project item has invalid 'id': {project_id!r}"
            )

        cached = self.cache_entries.get(project_id)
        if cached is not None:
            cached_repo, cached_at = cached
            if 0.0 <= (self.captured_at - cached_at).total_seconds() <= self.cache_ttl_seconds:
                return ProjectInfo(id=project_id, github_repo=cached_repo)

        project_obj = read_project_object(self.client, project_id)
        if isinstance(project_obj, dict):
            repo_raw = project_obj.get("repo")
            if repo_raw is not None and not isinstance(repo_raw, str):
                project_obj = self.client.shape_error(
                    PROJECT_GET_CMD, [project_id], "project object 'repo' must be string or null"
                )
        if isinstance(project_obj, AoError):
            self._leave_gap(project_obj, project_id)
            # The project stays listed with the repo it last had, so a repo it shares
            # with another project is still split between both.
            stale_repo = cached[0] if cached is not None else None
            return ProjectInfo(id=project_id, github_repo=stale_repo)

        github_repo = parse_github_repo(repo_raw)
        if self.cache_path is not None:
            self.cache_entries[project_id] = (github_repo, self.captured_at)
            self.cache_dirty = True
        return ProjectInfo(id=project_id, github_repo=github_repo)

    def _sessions(self) -> list[SessionSnapshot]:
        payload = self.client.read(SESSION_LS_CMD, want_object=True)
        if isinstance(payload, AoError):
            raise _ReadStop(self.client.stop(payload))
        raw_sessions = self._listed(payload, "data", SESSION_LS_CMD)
        sessions: list[SessionSnapshot] = []
        for item in raw_sessions:
            parsed = parse_session_item(item)
            if isinstance(parsed, UnknownRole):
                # The role is new to Timbre: the session is ignored, its project is read.
                self._gap(
                    GapScope.ITEM,
                    f"{SESSION_LS_CMD} role={parsed.role}",
                    f"unsupported session role {parsed.role!r}",
                    project_ids=(parsed.project_id,) if parsed.project_id else (),
                    session_id=parsed.session_id,
                )
                continue
            if isinstance(parsed, str):
                # An item that cannot be read freezes its project; without a readable
                # project there is nothing to freeze, and the item is only ignored.
                raw_pid = _known_identifier(
                    item.get("projectId") if isinstance(item, dict) else None
                )
                raw_sid = _known_identifier(
                    item.get("id") if isinstance(item, dict) else None
                )
                self._gap(
                    GapScope.PROJECT if raw_pid else GapScope.ITEM,
                    SESSION_LS_CMD,
                    parsed,
                    project_ids=(raw_pid,) if raw_pid else (),
                    session_id=raw_sid,
                )
                continue
            if parsed is not None:
                sessions.append(parsed)
        return sessions

    def _transcripts(self, sessions: list[SessionSnapshot]) -> list[SessionSnapshot]:
        # A session of a project that already has a gap is not read: the project is
        # not processed this tick, and every read costs time and transient budget.
        # A session whose read fails stays in the Foto, with its gap.
        enriched: list[SessionSnapshot] = []
        for session in sessions:
            if session.is_terminated or session.project_id in self.unread:
                enriched.append(session)
                continue
            transcript_read = _read_transcript(self.client, session)
            if isinstance(transcript_read, AoError):
                self._leave_gap(transcript_read, session.project_id, session.id)
                enriched.append(session)
                continue
            enriched.append(transcript_read)
        return enriched

    def _reviews(self, sessions: list[SessionSnapshot]) -> list[ReviewSnapshot]:
        reviews: list[ReviewSnapshot] = []
        for session in sessions:
            if session.role != "worker" or session.is_terminated:
                continue
            if session.project_id in self.unread:
                continue
            payload = self.client.read(REVIEW_LS_CMD, [session.id], item_scoped=True)
            if not isinstance(payload, AoError):
                parsed = _parse_review_list(payload, session)
                if not isinstance(parsed, str):
                    reviews.extend(parsed)
                    continue
                payload = self.client.shape_error(REVIEW_LS_CMD, [session.id], parsed)
            self._leave_gap(payload, session.project_id, session.id)
        return reviews

    def _open_prs(
        self,
        projects: list[ProjectInfo],
        sessions: list[SessionSnapshot],
        reviews: list[ReviewSnapshot],
    ) -> tuple[list[PrSnapshot], list[str], set[str]]:
        # Include projects whose orchestrator was recently terminated so F4 can still see open PRs.
        ownership = PrOwnership.of(sessions, reviews)
        repo_groups = _repo_groups(projects)
        open_prs: list[PrSnapshot] = []
        gh_errors: list[str] = []
        failed_gh_repos: set[str] = set()
        if not repo_groups:
            return open_prs, gh_errors, failed_gh_repos
        resolved_gh = self.gh_bin if self.gh_bin is not None else resolve_gh_binary()
        if not resolved_gh:
            gh_errors.append("gh binary not found")
            failed_gh_repos.update(repo_groups)
            return open_prs, gh_errors, failed_gh_repos

        client = GhClient(self.client.runner, resolved_gh, self.gh_timeout)
        for repo_key, (repo, project_ids) in repo_groups.items():
            payload, error = client.open_prs(repo)
            if error is not None:
                gh_errors.append(error)
                failed_gh_repos.add(repo_key)
                continue
            parsed = parse_gh_prs(payload, project_ids, ownership)
            if isinstance(parsed, str):
                gh_errors.append(f"gh pr list contract error for {repo}: {parsed}")
                failed_gh_repos.add(repo_key)
                continue
            open_prs.extend(parsed)
        return open_prs, gh_errors, failed_gh_repos

    def _listed(self, payload: dict[str, Any], key: str, template: str) -> list[Any]:
        if key not in payload:
            raise self._contract(template, (), f"missing required field {key!r}")
        raw = payload[key]
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise self._contract(template, (), f"invalid required field {key!r}")
        return raw

    def _gap(
        self,
        scope: GapScope,
        command: str,
        detail: str,
        *,
        fault: str = AoFault.CONTRACT.value,
        project_ids: tuple[str, ...] = (),
        session_id: str | None = None,
    ) -> None:
        self.gaps.append(
            ReadGap(
                scope=scope,
                command=command,
                fault=fault,
                detail=detail,
                project_ids=project_ids,
                session_id=session_id,
            )
        )
        if scope is GapScope.PROJECT:
            self.unread.update(project_ids)

    def _leave_gap(
        self,
        err: AoError,
        project_id: str,
        session_id: str | None = None,
    ) -> None:
        """Record a failed per-project read; OFFLINE still stops the whole read."""
        if err.fault is AoFault.OFFLINE:
            raise _ReadStop(DaemonOffline(reason=err.detail))
        self._gap(
            GapScope.PROJECT,
            err.command,
            err.detail,
            fault=err.fault.value,
            project_ids=(project_id,),
            session_id=session_id,
        )

    def _contract(
        self,
        template: str,
        args: Sequence[str],
        detail: str,
    ) -> _ReadStop:
        return _ReadStop(self.client.stop(self.client.shape_error(template, args, detail)))


def read_foto(
    client: AoClient,
    *,
    machine: str | None = None,
    gh_bin: str | None = None,
    repo_cache_path: Path | str | None = None,
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
    gh_timeout: float = DEFAULT_GH_TIMEOUT,
    now: Callable[[], datetime] | None = None,
) -> ReadOutcome:
    """Take a read-only Foto snapshot from Agent Orchestrator and GitHub.

    The client is the tick's own, built by `ao_client`, so one read costs one
    `AoClient` and its TRANSIENT budget. A global read (`ao status`, `ao project ls`,
    the `ao session ls` envelope) that fails stops the tick. A per-project read
    (`ao project get`, `ao session get`, `ao review ls`, one `session ls` item) that
    fails leaves a `PROJECT` gap on that project instead, and the read goes on with
    the others; only OFFLINE, or the `TRANSIENT_ITEM_LIMIT`-th transient item read,
    stops it (plan §3.4).
    """
    try:
        return _FotoReader(
            client=client,
            machine=machine,
            gh_bin=gh_bin,
            repo_cache_path=repo_cache_path,
            cache_ttl_seconds=cache_ttl_seconds,
            gh_timeout=gh_timeout,
            now=now,
        ).read()
    except _ReadStop as stop:
        return stop.outcome


def _known_identifier(value: Any) -> str | None:
    if isinstance(value, str) and value.strip() and not value.startswith("-"):
        return value
    return None


def _repo_groups(projects: list[ProjectInfo]) -> dict[str, tuple[str, list[str]]]:
    groups: dict[str, tuple[str, list[str]]] = {}
    for project in projects:
        if not project.github_repo:
            continue
        repo_key = project.github_repo.lower()
        if repo_key not in groups:
            groups[repo_key] = (project.github_repo, [project.id])
        else:
            groups[repo_key][1].append(project.id)
    return groups
