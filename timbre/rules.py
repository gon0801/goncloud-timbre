"""Versioned orchestrator/worker rules and safe AO project rule synchronization."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
from typing import Any

from timbre.dispatch import AO_SEND_TIMEOUT_SECONDS, ActionGuard, fact_client_message_id
from timbre.guard import (
    CmdResult,
    CommandRunner,
    LockViolationError,
    run_guarded,
    run_subprocess,
    validate_command,
)
from timbre.lector import (
    DEFAULT_AO_TIMEOUT,
    parse_session_item,
    resolve_ao_binary,
)
from timbre.models import CliContractError, DaemonOffline, SessionSnapshot
from timbre.state import atomic_write_json, atomic_write_text, default_state_dir

BLOCK_BEGIN = "<!-- TIMBRE-RULES:BEGIN -->"
BLOCK_END = "<!-- TIMBRE-RULES:END -->"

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


@dataclass(frozen=True, slots=True)
class RulesBundle:
    orchestrator_rules: str
    agent_rules: str

    def to_dict(self) -> dict[str, str]:
        return {
            "orchestrator_rules": self.orchestrator_rules,
            "agent_rules": self.agent_rules,
        }


@dataclass(frozen=True, slots=True)
class RulesCheckResult:
    project_id: str
    in_sync: bool
    orchestrator_in_sync: bool
    agent_in_sync: bool
    orchestrator_hash: str
    expected_orchestrator_hash: str
    agent_hash: str
    expected_agent_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "in_sync": self.in_sync,
            "orchestrator_in_sync": self.orchestrator_in_sync,
            "agent_in_sync": self.agent_in_sync,
            "orchestrator_hash": self.orchestrator_hash,
            "expected_orchestrator_hash": self.expected_orchestrator_hash,
            "agent_hash": self.agent_hash,
            "expected_agent_hash": self.expected_agent_hash,
        }


@dataclass(frozen=True, slots=True)
class RulesSyncResult:
    project_id: str
    changed: bool
    dry_run: bool
    orchestrator_updated: bool
    agent_updated: bool
    argv: tuple[str, ...]
    rules_path: str | None = None
    notified_sessions: tuple[str, ...] = ()
    notify_errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "changed": self.changed,
            "dry_run": self.dry_run,
            "orchestrator_updated": self.orchestrator_updated,
            "agent_updated": self.agent_updated,
            "argv": list(self.argv),
            "rules_path": self.rules_path,
            "notified_sessions": list(self.notified_sessions),
            "notify_errors": list(self.notify_errors),
        }


def default_rules_dir() -> Path:
    """Return the default `<repo_root>/rules` directory."""
    return Path(__file__).resolve().parent.parent / "rules"


def load_rules_bundle(rules_dir: Path | None = None) -> RulesBundle:
    """Load `orchestrator.md` and `worker.md` from `rules_dir`."""
    base = default_rules_dir() if rules_dir is None else Path(rules_dir)
    orch_path = base / "orchestrator.md"
    worker_path = base / "worker.md"

    orch_text = orch_path.read_text(encoding="utf-8").strip()
    worker_text = worker_path.read_text(encoding="utf-8").strip()

    if not orch_text:
        raise ValueError(f"Empty rules file: {orch_path}")
    if not worker_text:
        raise ValueError(f"Empty rules file: {worker_path}")
    if BLOCK_BEGIN in orch_text or BLOCK_END in orch_text:
        raise ValueError(f"Rules file must not contain reserved Timbre markers: {orch_path}")
    if BLOCK_BEGIN in worker_text or BLOCK_END in worker_text:
        raise ValueError(f"Rules file must not contain reserved Timbre markers: {worker_path}")

    return RulesBundle(
        orchestrator_rules=orch_text,
        agent_rules=worker_text,
    )


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def merge_managed_block(
    existing: str,
    managed_body: str,
    *,
    replace_all: bool = False,
) -> str:
    """Insert or replace the Timbre-managed block while preserving project instructions."""
    existing_norm = _normalize_newlines(existing)
    body = _normalize_newlines(managed_body).strip()
    if BLOCK_BEGIN in body or BLOCK_END in body:
        raise ValueError("managed rules body must not contain reserved Timbre markers")
    wrapped = f"{BLOCK_BEGIN}\n{body}\n{BLOCK_END}" if body else f"{BLOCK_BEGIN}\n{BLOCK_END}"

    if replace_all:
        return wrapped

    begin_count = existing_norm.count(BLOCK_BEGIN)
    end_count = existing_norm.count(BLOCK_END)
    if begin_count > 1 or end_count > 1:
        raise ValueError("duplicate Timbre rules markers found; fix manually or pass --replace")
    if begin_count != end_count:
        raise ValueError(
            "unclosed or orphan Timbre rules marker found; fix manually or pass --replace"
        )

    if begin_count == 1:
        begin_idx = existing_norm.find(BLOCK_BEGIN)
        end_idx = existing_norm.find(BLOCK_END)
        if end_idx < begin_idx:
            raise ValueError(
                "reversed Timbre rules markers found; fix manually or pass --replace"
            )
        end_pos = end_idx + len(BLOCK_END)
        return existing_norm[:begin_idx] + wrapped + existing_norm[end_pos:]

    if not existing_norm.strip():
        return wrapped

    return f"{existing_norm.rstrip()}\n\n{wrapped}"


def _short_hash(text: str) -> str:
    return hashlib.sha256(_normalize_newlines(text).strip().encode("utf-8")).hexdigest()[:12]


def _is_daemon_unreachable(result: CmdResult) -> bool:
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
    for token in text.split():
        parts = token.split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts[:2]):
            return token
    return text.splitlines()[0].strip()


def _fetch_project_rules(
    project_id: str,
    *,
    runner: CommandRunner,
    ao_bin: str | None,
    ao_timeout: float,
) -> tuple[str, Callable[[], str], str, str] | DaemonOffline | CliContractError:
    resolved_ao = ao_bin if ao_bin is not None else resolve_ao_binary()
    if not resolved_ao:
        return DaemonOffline(reason="ao binary not found")

    ao_version_cache: str | None = None

    def get_ao_version() -> str:
        nonlocal ao_version_cache
        if ao_version_cache is None:
            ao_version_cache = _read_ao_version(resolved_ao, runner, ao_timeout)
        return ao_version_cache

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

    proj_get_cmd = f"ao project get {project_id} --json"
    proj_get_res = run_guarded(
        runner, [resolved_ao, "project", "get", project_id, "--json"], ao_timeout, scope="read"
    )
    if proj_get_res.returncode != 0:
        if _is_daemon_unreachable(proj_get_res):
            return DaemonOffline(reason=_format_cmd_error(proj_get_res))
        return CliContractError(
            ao_version=get_ao_version(),
            command=proj_get_cmd,
            detail=_format_cmd_error(proj_get_res),
        )

    proj_payload, json_err = _parse_json(proj_get_res.stdout)
    if json_err is not None or not isinstance(proj_payload, dict):
        return CliContractError(
            ao_version=get_ao_version(),
            command=proj_get_cmd,
            detail=json_err or "project get payload is not a JSON object",
        )

    project_obj = proj_payload.get("project")
    if not isinstance(project_obj, dict):
        return CliContractError(
            ao_version=get_ao_version(),
            command=proj_get_cmd,
            detail="missing or invalid required field 'project'",
        )
    if not isinstance(project_obj.get("id"), str) or not project_obj["id"]:
        return CliContractError(
            ao_version=get_ao_version(),
            command=proj_get_cmd,
            detail="project object missing string 'id'",
        )

    config_obj = project_obj.get("config")
    if config_obj is None:
        config_obj = {}
    elif not isinstance(config_obj, dict):
        return CliContractError(
            ao_version=get_ao_version(),
            command=proj_get_cmd,
            detail="project object 'config' must be an object or null",
        )

    raw_orch = config_obj.get("orchestratorRules")
    if raw_orch is not None and not isinstance(raw_orch, str):
        return CliContractError(
            ao_version=get_ao_version(),
            command=proj_get_cmd,
            detail="project config 'orchestratorRules' must be a string or null",
        )

    raw_agent = config_obj.get("agentRules")
    if raw_agent is not None and not isinstance(raw_agent, str):
        return CliContractError(
            ao_version=get_ao_version(),
            command=proj_get_cmd,
            detail="project config 'agentRules' must be a string or null",
        )

    return resolved_ao, get_ao_version, raw_orch or "", raw_agent or ""


def check_project_rules(
    project_id: str,
    *,
    rules_dir: Path | None = None,
    replace_all: bool = False,
    runner: CommandRunner = run_subprocess,
    ao_bin: str | None = None,
    ao_timeout: float = DEFAULT_AO_TIMEOUT,
) -> RulesCheckResult | DaemonOffline | CliContractError:
    """Compare an AO project's live rules against the versioned Timbre rules bundle."""
    bundle = load_rules_bundle(rules_dir)
    fetched = _fetch_project_rules(
        project_id,
        runner=runner,
        ao_bin=ao_bin,
        ao_timeout=ao_timeout,
    )
    if isinstance(fetched, (DaemonOffline, CliContractError)):
        return fetched

    _resolved_ao, _get_ao_version, current_orch, current_agent = fetched
    expected_orch = merge_managed_block(
        current_orch,
        bundle.orchestrator_rules,
        replace_all=replace_all,
    )
    expected_agent = merge_managed_block(
        current_agent,
        bundle.agent_rules,
        replace_all=replace_all,
    )

    orch_in_sync = _normalize_newlines(current_orch).strip() == expected_orch.strip()
    agent_in_sync = _normalize_newlines(current_agent).strip() == expected_agent.strip()

    return RulesCheckResult(
        project_id=project_id,
        in_sync=orch_in_sync and agent_in_sync,
        orchestrator_in_sync=orch_in_sync,
        agent_in_sync=agent_in_sync,
        orchestrator_hash=_short_hash(current_orch),
        expected_orchestrator_hash=_short_hash(expected_orch),
        agent_hash=_short_hash(current_agent),
        expected_agent_hash=_short_hash(expected_agent),
    )


def _rules_epoch(path: Path, rules_hash: str) -> int:
    """Number each change of the coordinator rules; a retry of the same change keeps it.

    The epoch goes into the notice's client_message_id, so rolling back to rules a
    coordinator already heard about is a new message that AO will not deduplicate.
    """
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        recorded = {}
    epoch = recorded.get("epoch") if isinstance(recorded, dict) else None
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        epoch = 0
    if epoch and recorded.get("rules_hash") == rules_hash:
        return epoch
    atomic_write_json(path, {"rules_hash": rules_hash, "epoch": epoch + 1})
    return epoch + 1


def _notify_live_coordinators(
    project_id: str,
    orchestrator_rules: str,
    *,
    state_dir: Path | None,
    runner: CommandRunner,
    ao_bin: str,
    ao_timeout: float,
) -> tuple[str | None, tuple[str, ...], tuple[str, ...]]:
    """Hand the new coordinator rules to every live coordinator of the project.

    AO copies the rules into a session when it launches, so a coordinator that is
    already running only learns about new ones from a message pointing at them.
    Returns the rules file written, the sessions told, and what went wrong.
    """
    ls_res = run_guarded(
        runner,
        [ao_bin, "session", "ls", "-a", "--include-terminated", "--json"],
        ao_timeout,
        scope="read",
    )
    if ls_res.returncode != 0:
        return None, (), (f"ao session ls: {_format_cmd_error(ls_res)}",)
    payload, json_err = _parse_json(ls_res.stdout)
    raw_sessions = payload.get("data") if isinstance(payload, dict) else None
    if json_err is not None or not isinstance(raw_sessions, list):
        return None, (), (f"ao session ls: {json_err or 'missing list field data'}",)

    coordinators: list[SessionSnapshot] = []
    errors: list[str] = []
    for item in raw_sessions:
        session = parse_session_item(item)
        if isinstance(session, str):
            errors.append(f"ao session ls: {session}")
        elif (
            session is not None
            and session.project_id == project_id
            and session.role == "orchestrator"
            and not session.is_terminated
        ):
            coordinators.append(session)
    coordinators.sort(key=lambda session: session.id)
    if not coordinators:
        return None, (), tuple(errors)

    base = (default_state_dir() if state_dir is None else Path(state_dir)).resolve()
    path = base / "reglas" / f"{project_id}-coordinador.md"
    rules_hash = _short_hash(orchestrator_rules)
    epoch_path = path.with_suffix(".json")
    try:
        epoch = _rules_epoch(epoch_path, rules_hash)
    except OSError as exc:
        return None, (), (*errors, f"{epoch_path}: {exc}")
    try:
        atomic_write_text(path, orchestrator_rules + "\n")
    except OSError as exc:
        return None, (), (*errors, f"{path}: {exc}")

    message = (
        f"[TIMBRE] Reglas del coordinador actualizadas: lee entero {path} y aplícalas "
        "desde ahora; reemplazan las reglas Timbre que recibiste al arrancar."
    )
    guard = ActionGuard(coordinators)
    notified: list[str] = []
    for session in coordinators:
        try:
            argv = guard.build_ao_send_argv(
                ao_bin,
                session.id,
                message,
                client_message_id=fact_client_message_id(
                    f"rules:{project_id}:{session.id}:{epoch}:{rules_hash}"
                ),
            )
        except LockViolationError as exc:
            errors.append(f"{session.id}: {exc}")
            continue
        res = run_guarded(runner, argv, AO_SEND_TIMEOUT_SECONDS, scope="send")
        if res.returncode == 0:
            notified.append(session.id)
        else:
            errors.append(f"{session.id}: {_format_cmd_error(res)}")
    return str(path), tuple(notified), tuple(errors)


def sync_project_rules(
    project_id: str,
    *,
    rules_dir: Path | None = None,
    replace_all: bool = False,
    dry_run: bool = False,
    notify_live: bool = False,
    state_dir: Path | None = None,
    runner: CommandRunner = run_subprocess,
    ao_bin: str | None = None,
    ao_timeout: float = DEFAULT_AO_TIMEOUT,
) -> RulesSyncResult | DaemonOffline | CliContractError:
    """Safely sync versioned Timbre rules into an AO project using field flags only.

    When the coordinator rules change, or `notify_live` asks for it, every live
    coordinator is told to read them; a failed notice never undoes the sync.
    """
    bundle = load_rules_bundle(rules_dir)
    fetched = _fetch_project_rules(
        project_id,
        runner=runner,
        ao_bin=ao_bin,
        ao_timeout=ao_timeout,
    )
    if isinstance(fetched, (DaemonOffline, CliContractError)):
        return fetched

    resolved_ao, get_ao_version, current_orch, current_agent = fetched
    expected_orch = merge_managed_block(
        current_orch,
        bundle.orchestrator_rules,
        replace_all=replace_all,
    )
    expected_agent = merge_managed_block(
        current_agent,
        bundle.agent_rules,
        replace_all=replace_all,
    )

    orch_needed = _normalize_newlines(current_orch).strip() != expected_orch.strip()
    agent_needed = _normalize_newlines(current_agent).strip() != expected_agent.strip()

    def notify(result: RulesSyncResult) -> RulesSyncResult:
        if result.dry_run or not (result.orchestrator_updated or notify_live):
            return result
        rules_path, notified, errors = _notify_live_coordinators(
            project_id,
            bundle.orchestrator_rules,
            state_dir=state_dir,
            runner=runner,
            ao_bin=resolved_ao,
            ao_timeout=ao_timeout,
        )
        return replace(
            result,
            rules_path=rules_path,
            notified_sessions=notified,
            notify_errors=errors,
        )

    if not orch_needed and not agent_needed:
        return notify(
            RulesSyncResult(
                project_id=project_id,
                changed=False,
                dry_run=dry_run,
                orchestrator_updated=False,
                agent_updated=False,
                argv=(),
            )
        )

    argv: list[str] = [resolved_ao, "project", "set-config", project_id]
    if orch_needed:
        argv.extend(["--orchestrator-rules", expected_orch])
    if agent_needed:
        argv.extend(["--agent-rules", expected_agent])
    argv.append("--json")

    validate_command(argv, scope="rules_sync")

    if dry_run:
        return RulesSyncResult(
            project_id=project_id,
            changed=True,
            dry_run=True,
            orchestrator_updated=orch_needed,
            agent_updated=agent_needed,
            argv=tuple(argv),
        )

    set_cmd = f"ao project set-config {project_id} --json"
    set_res = run_guarded(runner, argv, ao_timeout, scope="rules_sync")
    if set_res.returncode != 0:
        if _is_daemon_unreachable(set_res):
            return DaemonOffline(reason=_format_cmd_error(set_res))
        return CliContractError(
            ao_version=get_ao_version(),
            command=set_cmd,
            detail=_format_cmd_error(set_res),
        )

    set_payload, json_err = _parse_json(set_res.stdout)
    if json_err is not None or not isinstance(set_payload, dict):
        return CliContractError(
            ao_version=get_ao_version(),
            command=set_cmd,
            detail=json_err or "project set-config payload is not a JSON object",
        )

    return notify(
        RulesSyncResult(
            project_id=project_id,
            changed=True,
            dry_run=False,
            orchestrator_updated=orch_needed,
            agent_updated=agent_needed,
            argv=tuple(argv),
        )
    )
