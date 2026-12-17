"""Versioned orchestrator/worker rules and safe AO project rule synchronization."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
from typing import Any

from timbre.ao import (
    AO_SEND_TIMEOUT_SECONDS,
    PROJECT_GET_CMD,
    PROJECT_LS_CMD,
    SESSION_LS_CMD,
    AoClient,
    AoError,
    cmd_detail,
    read_ready_status,
)
from timbre.guard import (
    ActionGuard,
    CommandRunner,
    LockViolationError,
    validate_command,
)
from timbre.keys import client_message_id as fact_client_message_id
from timbre.lector import ao_client, parse_session_item, read_project
from timbre.models import CliContractError, DaemonOffline, SessionSnapshot
from timbre.store import atomic_write_json, atomic_write_text, default_state_dir
from timbre.texts import rules_synced_notice

BLOCK_BEGIN = "<!-- TIMBRE-RULES:BEGIN -->"
BLOCK_END = "<!-- TIMBRE-RULES:END -->"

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


@dataclass(frozen=True, slots=True)
class _RuleSpec:
    """One of the two rules AO stores for a project: its config key, flag and bundle text."""

    name: str
    config_key: str
    flag: str
    bundle_text: Callable[[RulesBundle], str]


_RULES: tuple[_RuleSpec, ...] = (
    _RuleSpec(
        "orchestrator",
        "orchestratorRules",
        "--orchestrator-rules",
        lambda bundle: bundle.orchestrator_rules,
    ),
    _RuleSpec("agent", "agentRules", "--agent-rules", lambda bundle: bundle.agent_rules),
)


@dataclass(frozen=True, slots=True)
class _RulePlan:
    """What one rule holds now and what the versioned bundle would make of it."""

    spec: _RuleSpec
    current: str
    expected: str

    @property
    def in_sync(self) -> bool:
        return _normalize_newlines(self.current).strip() == self.expected.strip()


@dataclass(frozen=True, slots=True)
class _Plan:
    """Both rules of one project: the single thing `check` and `sync` read."""

    project_id: str
    client: AoClient
    rules: tuple[_RulePlan, ...]

    def rule(self, name: str) -> _RulePlan:
        return next(rule for rule in self.rules if rule.spec.name == name)

    @property
    def in_sync(self) -> bool:
        return all(rule.in_sync for rule in self.rules)

    def set_config_argv(self) -> list[str]:
        """The exact argv that writes only the rules that are out of sync."""
        argv = [self.client.ao_bin, "project", "set-config", self.project_id]
        for rule in self.rules:
            if not rule.in_sync:
                argv.extend([rule.spec.flag, rule.expected])
        return [*argv, "--json"]


def _ready_client(
    *,
    runner: CommandRunner | None,
    ao_bin: str | None,
) -> AoClient | DaemonOffline | CliContractError:
    client = ao_client(runner, ao_bin)
    if isinstance(client, DaemonOffline):
        return client
    status_payload = read_ready_status(client)
    if isinstance(status_payload, (DaemonOffline, CliContractError)):
        return status_payload
    return client


def _list_project_ids(client: AoClient) -> list[str] | DaemonOffline | CliContractError:
    payload = client.read(PROJECT_LS_CMD, want_object=True)
    if isinstance(payload, AoError):
        return client.stop(payload)
    raw_projects = payload.get("projects")
    if not isinstance(raw_projects, list):
        return client.stop(
            client.shape_error(PROJECT_LS_CMD, (), "missing or invalid list field 'projects'")
        )
    ids: list[str] = []
    for item in raw_projects:
        if not isinstance(item, dict):
            return client.stop(
                client.shape_error(PROJECT_LS_CMD, (), "project item is not an object")
            )
        pid = item.get("id")
        if not isinstance(pid, str) or not pid.strip() or pid.startswith("-"):
            return client.stop(
                client.shape_error(PROJECT_LS_CMD, (), f"project item has invalid 'id': {pid!r}")
            )
        ids.append(pid)
    return sorted(ids)


def _fetch_project_rules(
    project_id: str,
    *,
    runner: CommandRunner | None,
    ao_bin: str | None,
    client: AoClient | None = None,
) -> tuple[AoClient, dict[str, str]] | DaemonOffline | CliContractError:
    """Read the project's live rules: the client used and the text of each rule."""
    if client is None:
        ready = _ready_client(runner=runner, ao_bin=ao_bin)
        if isinstance(ready, (DaemonOffline, CliContractError)):
            return ready
        client = ready

    project_obj = read_project(client, project_id, attribute=False)
    if not isinstance(project_obj, dict):
        return project_obj

    def contract(detail: str) -> DaemonOffline | CliContractError:
        return client.stop(client.shape_error(PROJECT_GET_CMD, [project_id], detail))

    config_obj = project_obj.get("config")
    if config_obj is None:
        config_obj = {}
    elif not isinstance(config_obj, dict):
        return contract("project object 'config' must be an object or null")

    current: dict[str, str] = {}
    for spec in _RULES:
        raw = config_obj.get(spec.config_key)
        if raw is not None and not isinstance(raw, str):
            return contract(f"project config '{spec.config_key}' must be a string or null")
        current[spec.config_key] = raw or ""
    return client, current


def _plan(
    project_id: str,
    *,
    bundle: RulesBundle,
    fetched: tuple[AoClient, dict[str, str]],
    replace_all: bool,
) -> _Plan:
    """Merge the bundle into what AO holds, once, for both `check` and `sync`."""
    client, current = fetched
    return _Plan(
        project_id=project_id,
        client=client,
        rules=tuple(
            _RulePlan(
                spec,
                current[spec.config_key],
                merge_managed_block(
                    current[spec.config_key],
                    spec.bundle_text(bundle),
                    replace_all=replace_all,
                ),
            )
            for spec in _RULES
        ),
    )


def check_project_rules(
    project_id: str,
    *,
    rules_dir: Path | None = None,
    replace_all: bool = False,
    runner: CommandRunner | None = None,
    ao_bin: str | None = None,
    _client: AoClient | None = None,
    _bundle: RulesBundle | None = None,
) -> RulesCheckResult | DaemonOffline | CliContractError:
    """Compare an AO project's live rules against the versioned Timbre rules bundle."""
    bundle = load_rules_bundle(rules_dir) if _bundle is None else _bundle
    fetched = _fetch_project_rules(
        project_id,
        runner=runner,
        ao_bin=ao_bin,
        client=_client,
    )
    if isinstance(fetched, (DaemonOffline, CliContractError)):
        return fetched

    plan = _plan(project_id, bundle=bundle, fetched=fetched, replace_all=replace_all)
    orchestrator = plan.rule("orchestrator")
    agent = plan.rule("agent")
    return RulesCheckResult(
        project_id=project_id,
        in_sync=plan.in_sync,
        orchestrator_in_sync=orchestrator.in_sync,
        agent_in_sync=agent.in_sync,
        orchestrator_hash=_short_hash(orchestrator.current),
        expected_orchestrator_hash=_short_hash(orchestrator.expected),
        agent_hash=_short_hash(agent.current),
        expected_agent_hash=_short_hash(agent.expected),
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
    client: AoClient,
) -> tuple[str | None, tuple[str, ...], tuple[str, ...]]:
    """Hand the new coordinator rules to every live coordinator of the project.

    AO copies the rules into a session when it launches, so a coordinator that is
    already running only learns about new ones from a message pointing at them.
    Returns the rules file written, the sessions told, and what went wrong.
    """
    payload = client.read(SESSION_LS_CMD)
    if isinstance(payload, AoError):
        return None, (), (f"ao session ls: {payload.detail}",)
    raw_sessions = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(raw_sessions, list):
        return None, (), ("ao session ls: missing list field data",)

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

    message = rules_synced_notice(path)
    guard = ActionGuard(coordinators)
    notified: list[str] = []
    for session in coordinators:
        try:
            argv = guard.build_ao_send_argv(
                client.ao_bin,
                session.id,
                message,
                client_message_id=fact_client_message_id(
                    f"rules:{project_id}:{session.id}:{epoch}:{rules_hash}"
                ),
            )
        except LockViolationError as exc:
            errors.append(f"{session.id}: {exc}")
            continue
        res = client.send(argv, timeout=AO_SEND_TIMEOUT_SECONDS)
        if res.returncode == 0:
            notified.append(session.id)
        else:
            errors.append(f"{session.id}: {cmd_detail(res)}")
    return str(path), tuple(notified), tuple(errors)


def sync_project_rules(
    project_id: str,
    *,
    rules_dir: Path | None = None,
    replace_all: bool = False,
    dry_run: bool = False,
    notify_live: bool = False,
    state_dir: Path | None = None,
    runner: CommandRunner | None = None,
    ao_bin: str | None = None,
    _client: AoClient | None = None,
    _bundle: RulesBundle | None = None,
) -> RulesSyncResult | DaemonOffline | CliContractError:
    """Safely sync versioned Timbre rules into an AO project using field flags only.

    When the coordinator rules change, or `notify_live` asks for it, every live
    coordinator is told to read them; a failed notice never undoes the sync.
    """
    bundle = load_rules_bundle(rules_dir) if _bundle is None else _bundle
    fetched = _fetch_project_rules(
        project_id,
        runner=runner,
        ao_bin=ao_bin,
        client=_client,
    )
    if isinstance(fetched, (DaemonOffline, CliContractError)):
        return fetched

    plan = _plan(project_id, bundle=bundle, fetched=fetched, replace_all=replace_all)
    client = plan.client
    orchestrator = plan.rule("orchestrator")
    agent = plan.rule("agent")
    orch_needed = not orchestrator.in_sync
    agent_needed = not agent.in_sync

    def notify(result: RulesSyncResult) -> RulesSyncResult:
        if result.dry_run or not (result.orchestrator_updated or notify_live):
            return result
        rules_path, notified, errors = _notify_live_coordinators(
            project_id,
            bundle.orchestrator_rules,
            state_dir=state_dir,
            client=client,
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

    argv = plan.set_config_argv()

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

    set_payload = client.set_config(argv)
    if isinstance(set_payload, AoError):
        return client.stop(set_payload)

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


@dataclass(frozen=True, slots=True)
class ProjectRulesError:
    """One project that could not be checked or synced during a `--all` sweep."""

    project_id: str
    status: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "project_id": self.project_id,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class AllRulesCheckResult:
    projects: tuple[RulesCheckResult, ...]
    errors: tuple[ProjectRulesError, ...] = ()

    @property
    def in_sync(self) -> bool:
        return not self.errors and all(item.in_sync for item in self.projects)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "in_sync": self.in_sync,
            "projects": [item.to_dict() for item in self.projects],
        }
        if self.errors:
            payload["errors"] = [err.to_dict() for err in self.errors]
        return payload


@dataclass(frozen=True, slots=True)
class AllRulesSyncResult:
    dry_run: bool
    projects: tuple[RulesSyncResult, ...]
    errors: tuple[ProjectRulesError, ...] = ()

    @property
    def changed(self) -> bool:
        return any(item.changed for item in self.projects)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "changed": self.changed,
            "dry_run": self.dry_run,
            "projects": [item.to_dict() for item in self.projects],
        }
        if self.errors:
            payload["errors"] = [err.to_dict() for err in self.errors]
        return payload


def _project_error(
    project_id: str, err: DaemonOffline | CliContractError | ValueError | OSError
) -> ProjectRulesError:
    if isinstance(err, DaemonOffline):
        return ProjectRulesError(project_id, "daemon_offline", err.reason)
    if isinstance(err, CliContractError):
        return ProjectRulesError(project_id, "cli_contract_error", err.detail)
    return ProjectRulesError(project_id, "rules_error", str(err))


def check_all_project_rules(
    *,
    rules_dir: Path | None = None,
    replace_all: bool = False,
    runner: CommandRunner | None = None,
    ao_bin: str | None = None,
) -> AllRulesCheckResult | DaemonOffline | CliContractError:
    """Check versioned Timbre rules across every project registered in AO."""
    bundle = load_rules_bundle(rules_dir)
    client = _ready_client(runner=runner, ao_bin=ao_bin)
    if isinstance(client, (DaemonOffline, CliContractError)):
        return client
    project_ids = _list_project_ids(client)
    if isinstance(project_ids, (DaemonOffline, CliContractError)):
        return project_ids
    results: list[RulesCheckResult] = []
    errors: list[ProjectRulesError] = []
    for project_id in project_ids:
        try:
            outcome = check_project_rules(
                project_id,
                replace_all=replace_all,
                _client=client,
                _bundle=bundle,
            )
        except (OSError, ValueError) as exc:
            errors.append(_project_error(project_id, exc))
            continue
        if isinstance(outcome, (DaemonOffline, CliContractError)):
            errors.append(_project_error(project_id, outcome))
            continue
        results.append(outcome)
    return AllRulesCheckResult(projects=tuple(results), errors=tuple(errors))


def sync_all_project_rules(
    *,
    rules_dir: Path | None = None,
    replace_all: bool = False,
    dry_run: bool = False,
    notify_live: bool = False,
    state_dir: Path | None = None,
    runner: CommandRunner | None = None,
    ao_bin: str | None = None,
) -> AllRulesSyncResult | DaemonOffline | CliContractError:
    """Sync versioned Timbre rules across every project registered in AO."""
    bundle = load_rules_bundle(rules_dir)
    client = _ready_client(runner=runner, ao_bin=ao_bin)
    if isinstance(client, (DaemonOffline, CliContractError)):
        return client
    project_ids = _list_project_ids(client)
    if isinstance(project_ids, (DaemonOffline, CliContractError)):
        return project_ids
    results: list[RulesSyncResult] = []
    errors: list[ProjectRulesError] = []
    for project_id in project_ids:
        try:
            outcome = sync_project_rules(
                project_id,
                replace_all=replace_all,
                dry_run=dry_run,
                notify_live=notify_live,
                state_dir=state_dir,
                _client=client,
                _bundle=bundle,
            )
        except (OSError, ValueError) as exc:
            errors.append(_project_error(project_id, exc))
            continue
        if isinstance(outcome, (DaemonOffline, CliContractError)):
            errors.append(_project_error(project_id, outcome))
            continue
        results.append(outcome)
    return AllRulesSyncResult(dry_run=dry_run, projects=tuple(results), errors=tuple(errors))
