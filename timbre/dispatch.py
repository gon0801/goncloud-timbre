"""Timbre dispatcher: ActionGuard lock, rate cap, wake verification, and Telegram channel."""

from __future__ import annotations

from collections.abc import Callable, Container, Mapping, Sequence
import contextlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import socket
from typing import Any, Literal

from timbre import keys as timbre_keys
from timbre.detector import detect_with_held, f9_fact_key
from timbre.guard import (
    _REMOTE_TG_SCRIPT,
    CmdResult,
    CommandRunner,
    LockViolationError,
    build_ssh_telegram_argv as _build_ssh_telegram_argv,
    execute_guarded,
    run_guarded,
    run_subprocess,
)
from timbre.lector import (
    read_foto,
    resolve_ao_binary,
)
from timbre.models import (
    MAX_NOTICE_LEN,
    CliContractError,
    DaemonOffline,
    DetectorConfig,
    FactTarget,
    Foto,
    FotoOk,
    GapScope,
    Hecho,
    PrSnapshot,
    ReadGap,
    SessionSnapshot,
    TurnSnapshot,
    format_utc_timestamp,
    parse_utc_timestamp,
)
from timbre.quota import (
    NO_HOUR_LABEL,
    QUOTA_TEXT_TZ_LABEL,
    ProviderStop,
    ProviderStopKind,
    classify_provider_stop,
    entry_next_check,
    entry_text,
    is_quota_error,
    next_check_after_probe,
    probe_summary,
    supersedes,
)
from timbre.state import (
    PidLock,
    QuotaWait,
    SilenceStore,
    StateCorruptionError,
    TimbreState,
    append_jsonl,
    atomic_write_json,
    load_last_foto,
    save_last_foto,
)
from timbre.source import code_commit

AO_SEND_TIMEOUT_SECONDS = 15.0
AO_READ_TIMEOUT_SECONDS = 10.0

# A model id names its provider before the slash: `deepseek/deepseek-flash` bills to
# DeepSeek. Only the providers seen on these machines get a display name; anything
# else stays unnamed rather than guessed.
_MODEL_PROVIDERS: dict[str, str] = {
    "opencode": "OpenCode",
    "deepseek": "DeepSeek",
}


class ActionGuard:
    """Hard-coded capability lock restricting Timbre to `ao send` on live orchestrators."""

    ALLOWED_AO_SUBCOMMANDS: frozenset[str] = frozenset({"send"})
    MESSAGE_PREFIX: str = "[TIMBRE] "
    MAX_MESSAGE_LEN: int = MAX_NOTICE_LEN

    def __init__(self, sessions: Sequence[SessionSnapshot]) -> None:
        self._sessions: dict[str, SessionSnapshot] = {s.id: s for s in sessions}

    @classmethod
    def assert_allowed_subcommand(cls, subcommand: str) -> None:
        if subcommand not in cls.ALLOWED_AO_SUBCOMMANDS:
            raise LockViolationError(
                f"AO subcommand {subcommand!r} is forbidden; allowed={sorted(cls.ALLOWED_AO_SUBCOMMANDS)}"
            )

    def build_ao_send_argv(
        self,
        ao_bin: str,
        session_id: str,
        message: str,
        *,
        client_message_id: str,
        recover_only: bool = False,
    ) -> list[str]:
        if not isinstance(ao_bin, str) or not ao_bin.strip():
            raise LockViolationError("ao_bin must be a non-empty string")

        session = self._sessions.get(session_id)
        if session is None:
            raise LockViolationError(f"session {session_id!r} not found in current Foto")
        if session.role != "orchestrator":
            raise LockViolationError(
                f"session {session_id!r} has role {session.role!r}; only 'orchestrator' is allowed"
            )
        if session.is_terminated:
            raise LockViolationError(
                f"session {session_id!r} is terminated; cannot send to terminated orchestrator"
            )

        if not isinstance(client_message_id, str) or not client_message_id.strip():
            raise LockViolationError("client_message_id must be a non-empty string")

        if recover_only:
            argv = [
                ao_bin,
                "send",
                "--session",
                session_id,
                "--steer",
                "--client-message-id",
                client_message_id,
                "--recover-only",
            ]
        else:
            if not isinstance(message, str) or not message.startswith(self.MESSAGE_PREFIX):
                raise LockViolationError(
                    f"message must start with {self.MESSAGE_PREFIX!r}"
                )
            if len(message) > self.MAX_MESSAGE_LEN:
                raise LockViolationError(
                    f"message length {len(message)} exceeds max {self.MAX_MESSAGE_LEN}"
                )
            argv = [
                ao_bin,
                "send",
                "--session",
                session_id,
                "--steer",
                "--client-message-id",
                client_message_id,
                "--message",
                message,
            ]

        self.assert_allowed_subcommand(argv[1])
        return argv


@dataclass(frozen=True, slots=True)
class NotifyResult:
    ok: bool
    detail: str


Notifier = Callable[[str], NotifyResult]


def make_ssh_telegram_notifier(
    ssh_host: str = "goncloud",
    timeout: float = 10.0,
) -> Notifier:
    """Create a Notifier that delivers HTML-escaped Telegram alerts via SSH on goncloud."""

    def _notify(text: str) -> NotifyResult:
        cmd = _build_ssh_telegram_argv(ssh_host, timeout)
        completed = execute_guarded(
            cmd,
            timeout + 5.0,
            scope="notify",
            stdin_text=json.dumps({"text": text}, ensure_ascii=False),
        )
        if completed.returncode == 0:
            return NotifyResult(ok=True, detail=completed.stdout.strip() or "ok")
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"
        return NotifyResult(ok=False, detail=detail.splitlines()[0])

    return _notify


def fact_client_message_id(fact_key: str) -> str:
    """Derive a deterministic 24-hex idempotency key for ao send."""
    return hashlib.sha256(fact_key.encode("utf-8")).hexdigest()[:24]


_FRIENDLY_MACHINES: dict[str, str] = {
    "mac.lan": "MacBook Pro",
    "gons-mac-mini-2.local": "Mac Mini",
    "gons-mac-mini.local": "Mac Mini",
    "gons-mac-mini-2": "Mac Mini",
    "gon-pc": "Gon-PC",
}


def _friendly_machine_name(machine: str) -> str:
    return _FRIENDLY_MACHINES.get(machine.strip().lower(), machine)


def _format_david_hecho_message(hecho: Hecho, machine: str) -> str:
    friendly = _friendly_machine_name(machine)
    pid = hecho.project_id
    if hecho.kind == "F4_orch_terminated":
        return (
            f"Timbre en {friendly}, proyecto {pid}.\n"
            f"Se cerró el coordinador y queda trabajo pendiente. "
            f"Abre Agent Orchestrator en {friendly} para reanudarlo."
        )
    if hecho.kind == "F5_stalled_2h":
        return (
            f"Timbre en {friendly}, proyecto {pid}.\n"
            f"El proyecto lleva más de 2 horas sin avance y tiene trabajo pendiente. "
            f"Revisa Agent Orchestrator en {friendly} para ver si está detenido."
        )
    return f"Timbre en {friendly}, proyecto {pid}.\n{hecho.summary}"


def _nonstandard_alert_key(session: SessionSnapshot, machine: str) -> str:
    if session.activity == "waiting_input":
        return f"nonstd:{machine}:{session.id}:waiting_input"
    raw = session.activity_detail or "unknown"
    return f"nonstd:{machine}:{session.id}:unknown:{raw}"


def _format_nonstandard_alert(session: SessionSnapshot, machine: str) -> str:
    friendly = _friendly_machine_name(machine)
    if session.activity == "waiting_input":
        return (
            f"Timbre en {friendly}.\n"
            f"La sesión {session.id} del proyecto {session.project_id} está esperando a una persona.\n"
            "Qué significa: no va a avanzar hasta que alguien le responda, y Timbre no la despierta. "
            f"Hace falta que revises Agent Orchestrator en {friendly} y le contestes. "
            "Este aviso llega una sola vez por sesión."
        )
    raw = session.activity_detail or "desconocida"
    return (
        f"Timbre en {friendly}.\n"
        f"La sesión {session.id} del proyecto {session.project_id} reporta una actividad "
        f"que Timbre no conoce ({raw}).\n"
        "Qué significa: ese proyecto puede quedarse quieto sin aviso mientras dure, y Timbre "
        "no despierta la sesión. No hace falta que hagas nada si pasa una sola vez; si se repite, "
        f"revisa la versión de Agent Orchestrator en {friendly}. "
        "Este aviso llega una sola vez por sesión."
    )


def format_timbre_message(hecho: Hecho) -> str:
    """Format a single fact as a coordinator nudge."""
    return format_notice_message(Notice(facts=(hecho,)))


_CI_NOTICE_KINDS: frozenset[str] = frozenset({"F1_worker_idle", "F2_ci_done"})


@dataclass(frozen=True, slots=True)
class Notice:
    """One coordinator send: a single fact, or every fact of one quiet occasion."""

    facts: tuple[Hecho, ...]

    @property
    def lead(self) -> Hecho:
        return self.facts[0]

    @property
    def project_id(self) -> str:
        return self.lead.project_id

    @property
    def target(self) -> FactTarget:
        return self.lead.target

    @property
    def orchestrator_id(self) -> str | None:
        return self.lead.orchestrator_id

    @property
    def kind_label(self) -> str:
        return "+".join(sorted({hecho.kind for hecho in self.facts}))

    @property
    def fact_key(self) -> str:
        return "|".join(hecho.fact_key for hecho in self.facts)


def _alert_nonstandard_session(
    *,
    state: TimbreState,
    state_path: Path,
    notifier: Notifier,
    session: SessionSnapshot,
    machine: str,
    now_dt: datetime,
    config: TickConfig,
    record_event: Callable[[dict[str, Any]], None],
) -> None:
    key = _nonstandard_alert_key(session, machine)
    if key in state.notified_nonstandard:
        return
    text = _format_nonstandard_alert(session, machine)
    kind = f"{session.activity}_activity"
    if config.dry_run:
        record_event(
            {
                "ts": format_utc_timestamp(now_dt),
                "event": "dry_run_notify_david",
                "fact_key": key,
                "kind": kind,
                "text": text,
            }
        )
        return
    if _has_pending_alert(state, key):
        return
    res = _send_or_queue_david(
        state=state,
        state_path=state_path,
        notifier=notifier,
        fact_key=key,
        text=text,
        now_dt=now_dt,
        kind=kind,
        project_id=session.project_id,
    )
    if res.ok:
        state.notified_nonstandard[key] = format_utc_timestamp(now_dt)
        state.save(state_path)
    record_event(
        {
            "ts": format_utc_timestamp(now_dt),
            "event": "nonstandard_session_activity",
            "project_id": session.project_id,
            "session_id": session.id,
            "activity": session.activity,
            "activity_detail": session.activity_detail,
            "notified": res.ok,
        }
    )


def _coalesce_hechos(hechos: Sequence[Hecho]) -> tuple[Notice, ...]:
    """Send one notice per quiet occasion: a worker's F1 and its PRs' F2_ci_done share it."""
    grouped: dict[tuple[str, str, str | None, str], list[Hecho]] = {}
    batches: list[list[Hecho]] = []
    for hecho in hechos:
        key = (
            (hecho.project_id, hecho.target, hecho.orchestrator_id, hecho.session_id)
            if hecho.kind in _CI_NOTICE_KINDS
            and hecho.target == "orchestrator"
            and hecho.session_id is not None
            else None
        )
        if key is None:
            batches.append([hecho])
            continue
        batch = grouped.get(key)
        if batch is None:
            batch = grouped[key] = []
            batches.append(batch)
        batch.append(hecho)
    return tuple(
        Notice(facts=tuple(sorted(batch, key=lambda hecho: (hecho.kind, hecho.fact_key))))
        for batch in batches
    )


def _fit_notices(notices: Sequence[Notice]) -> tuple[Notice, ...]:
    """Split a notice the message cap would truncate, so no fact is lost to the cut."""
    fitted: list[Notice] = []
    for notice in notices:
        remaining = list(notice.facts)
        while remaining:
            chosen: list[Hecho] = []
            for hecho in remaining:
                if chosen and len(
                    _notice_text(Notice(facts=tuple([*chosen, hecho])))
                ) > ActionGuard.MAX_MESSAGE_LEN:
                    break
                chosen.append(hecho)
            fitted.append(Notice(facts=tuple(chosen)))
            remaining = remaining[len(chosen) :]
    return tuple(fitted)


def _split_by_recovery(
    notices: Sequence[Notice],
    recovery_cids: Mapping[str, str],
) -> tuple[tuple[Notice, str | None], ...]:
    """Split each notice by the client_message_id its facts were last sent under."""
    batches: list[tuple[Notice, str | None]] = []
    for notice in notices:
        groups: dict[str | None, list[Hecho]] = {}
        seen: list[str | None] = []
        for hecho in notice.facts:
            cid = recovery_cids.get(hecho.fact_key)
            batch = groups.get(cid)
            if batch is None:
                batch = groups[cid] = []
                seen.append(cid)
            batch.append(hecho)
        for cid in seen:
            batches.append((Notice(facts=tuple(groups[cid])), cid))
    return tuple(batches)


def _plan_notices(
    hechos: Sequence[Hecho],
    recovery_cids: Mapping[str, str],
) -> tuple[tuple[Notice, str | None], ...]:
    """Plan one send per quiet occasion, per unconfirmed message, and per message cap."""
    planned: list[tuple[Notice, str | None]] = []
    for notice, cid in _split_by_recovery(_coalesce_hechos(hechos), recovery_cids):
        for fitted in _fit_notices((notice,)):
            planned.append((fitted, cid))
    return tuple(planned)


def _notice_text(notice: Notice) -> str:
    if len(notice.facts) == 1:
        body = " ".join(notice.facts[0].summary.split())
    else:
        body = "; ".join(
            f"{hecho.kind}: {' '.join(hecho.summary.split())}" for hecho in notice.facts
        )
    return f"{ActionGuard.MESSAGE_PREFIX}{notice.kind_label} ({notice.project_id}): {body}"


def format_notice_message(notice: Notice) -> str:
    """Format one coordinator nudge with [TIMBRE] prefix and <= 400 chars."""
    raw = _notice_text(notice)
    if len(raw) <= ActionGuard.MAX_MESSAGE_LEN:
        return raw
    return raw[: ActionGuard.MAX_MESSAGE_LEN - 3] + "..."


@dataclass(frozen=True, slots=True)
class TickConfig:
    rate_cap_per_hour: int = 0
    max_unanswered_alerts: int = 2
    idle_seconds: int = 120
    stall_seconds: int = 600
    cut_fresh_seconds: int = 900
    # The projects this tick may act on; `None` is all of them. After the read,
    # `run_tick` narrows it to the projects read whole (`_ProcessedProjects`).
    only_projects: Container[str] | None = None
    dry_run: bool = False


# A project left unread this long, for any reason, sounds once per episode (plan §3.4).
UNREADABLE_ALERT_SECONDS = 600


@dataclass(frozen=True, slots=True)
class _ProcessedProjects:
    """`--only-project` ∩ the projects read whole: the projects this tick acts on.

    A project with a `PROJECT` gap is handled exactly like one outside
    `--only-project`: no facts, its quota and wakes untouched, its queued alerts
    waiting, its memory frozen.
    """

    only: Container[str] | None
    unread: frozenset[str]

    def __contains__(self, project_id: object) -> bool:
        if project_id in self.unread:
            return False
        return self.only is None or project_id in self.only


@dataclass(frozen=True, slots=True)
class TickReport:
    status: Literal["ok", "busy", "daemon_offline", "cli_contract_error", "state_error"]
    actions: tuple[dict[str, Any], ...]
    hechos_count: int
    machine: str
    ao_version: str | None = None
    code_commit: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "machine": self.machine,
            "ao_version": self.ao_version,
            "code_commit": self.code_commit,
            "hechos_count": self.hechos_count,
            "actions": list(self.actions),
        }


def _find_live_orchestrator(
    sessions: Sequence[SessionSnapshot],
    project_id: str,
    preferred_id: str | None = None,
) -> SessionSnapshot | None:
    live = [
        s
        for s in sessions
        if s.project_id == project_id and s.role == "orchestrator" and not s.is_terminated
    ]
    if not live:
        return None
    if preferred_id is not None:
        for session in live:
            if session.id == preferred_id:
                return session
    return max(live, key=lambda s: (s.updated_at, s.id))


def _has_pending_alert(state: TimbreState, fact_key: str) -> bool:
    return any(item.get("fact_key") == fact_key for item in state.pending_david_alerts)


def _send_or_queue_david(
    *,
    state: TimbreState,
    state_path: Path,
    notifier: Notifier,
    fact_key: str,
    text: str,
    now_dt: datetime,
    kind: str,
    project_id: str | None,
) -> NotifyResult:
    res = notifier(text)
    ts_str = format_utc_timestamp(now_dt)
    if res.ok:
        state.sent_keys[fact_key] = {
            "status": "sent",
            "updated_at": ts_str,
            "target": "david",
            "kind": kind,
        }
    elif not _has_pending_alert(state, fact_key):
        state.pending_david_alerts.append(
            {
                "fact_key": fact_key,
                "text": text,
                "queued_at": ts_str,
                "kind": kind,
                "project_id": project_id,
            }
        )
    state.save(state_path)
    return res


_CID_NOT_FOUND_MARKERS: tuple[str, ...] = (
    "unknown client-message-id",
    "unknown client_message_id",
    "client-message-id not found",
    "client_message_id not found",
    "message not found",
    "no pending message",
)


def _is_cid_not_found(res: CmdResult) -> bool:
    combined = f"{res.stderr}\n{res.stdout}".lower()
    if any(marker in combined for marker in _CID_NOT_FOUND_MARKERS):
        return True
    has_cid_mention = (
        "client-message-id" in combined
        or "client_message_id" in combined
        or "client message id" in combined
    )
    return has_cid_mention and "not found" in combined


def _corrupt_file_fingerprint(path: Path) -> str:
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return f"{resolved}:sha256:{digest}"
    except OSError:
        try:
            st = path.stat()
            return f"{resolved}:stat:{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            return f"{resolved}:unreadable"


def _read_corruption_marker(marker_path: Path) -> str | None:
    if not marker_path.is_file():
        return None
    try:
        payload = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict) and isinstance(payload.get("fingerprint"), str):
        return payload["fingerprint"]
    return None


def _extract_f2_ci_pr(hecho: Hecho) -> tuple[str, int] | None:
    if hecho.kind != "F2_ci_done":
        return None
    prefix = f"f2b:{hecho.project_id}:pr"
    if not hecho.fact_key.startswith(prefix):
        return None
    rest = hecho.fact_key[len(prefix) :]
    num_str = rest.split(":", 1)[0]
    try:
        return (hecho.project_id, int(num_str))
    except ValueError:
        return None


def _extract_failed_gh_repos(curr_foto: Foto) -> set[str]:
    if curr_foto.failed_gh_repos:
        return {repo.lower() for repo in curr_foto.failed_gh_repos}
    failed: set[str] = set()
    if not curr_foto.gh_errors:
        return failed
    all_repos = {
        project.github_repo.lower()
        for project in curr_foto.projects
        if project.github_repo
    }
    for err in curr_foto.gh_errors:
        err_lower = err.lower()
        if "gh binary not found" in err_lower:
            return set(all_repos)
        matched_exact = False
        for repo_lower in all_repos:
            if f" for {repo_lower}:" in err_lower:
                failed.add(repo_lower)
                matched_exact = True
        if not matched_exact:
            for repo_lower in all_repos:
                if repo_lower in err_lower:
                    failed.add(repo_lower)
    return failed


def _quota_timeline(
    foto: Foto,
) -> dict[str, list[tuple[datetime, SessionSnapshot, TurnSnapshot]]]:
    """Group dated quota failures and recoveries in completion order."""
    projects: dict[str, list[tuple[datetime, SessionSnapshot, TurnSnapshot]]] = {}
    for session in foto.sessions:
        if session.is_terminated or not session.project_id:
            continue
        for turn in (*session.completed_turns, *session.failed_turns):
            finished_at = turn.completed_at
            if finished_at is None:
                continue
            if turn.state == "failed" and classify_provider_stop(turn.error) is None:
                continue
            projects.setdefault(session.project_id, []).append((finished_at, session, turn))
    for turns in projects.values():
        turns.sort(key=lambda item: (item[0], item[2].id))
    return projects


def _resumed_after_failure(session: SessionSnapshot, failed_at: datetime) -> bool:
    return (
        session.open_turn is not None
        and session.open_turn.started_at > failed_at
        and session.progress is not None
        and session.progress.last_entry_at >= session.open_turn.started_at
    )


def _quota_probe_key(pid: str, wait: QuotaWait) -> str:
    """The source turn identifies the incident and stays fixed through retries."""
    return f"qback:{pid}:{wait.source_turn_id}:{wait.probe_seq}"


def _provider_for_model(model: Any) -> str | None:
    if not isinstance(model, str) or "/" not in model:
        return None
    return _MODEL_PROVIDERS.get(model.split("/", 1)[0].strip().lower())


def _project_default_provider(
    runner: CommandRunner,
    ao_bin: str,
    project_id: str,
    role: str,
) -> str | None:
    """Name the account a role runs by default, as context for a bare balance error.

    A bare `402 - Insufficient Balance` names no provider, and a session can be
    spawned with a model of its own, so this is what the project is configured with,
    never a claim about which account is empty. A failed read leaves it unnamed,
    which is what the notice did before this lookup existed.
    """
    try:
        res = run_guarded(
            runner,
            [ao_bin, "project", "get", project_id, "--json"],
            AO_READ_TIMEOUT_SECONDS,
            scope="read",
        )
    except LockViolationError:
        # A name is worth nothing next to a tick that stops: drop the label instead.
        return None
    if res.returncode != 0:
        return None
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    project = payload.get("project") if isinstance(payload, dict) else None
    config = project.get("config") if isinstance(project, dict) else None
    section = config.get(role) if isinstance(config, dict) else None
    agent_config = section.get("agentConfig") if isinstance(section, dict) else None
    model = agent_config.get("model") if isinstance(agent_config, dict) else None
    return _provider_for_model(model)


def _quota_entry_text(project_id: str, wait: QuotaWait, machine: str, now: datetime) -> str:
    return entry_text(
        kind=wait.kind,
        project_id=project_id,
        machine_name=_friendly_machine_name(machine),
        provider=wait.provider,
        default_provider=wait.default_provider,
        resume_at=wait.resume_at,
        now=now,
    )


def _notify_quota_entry(
    *,
    pid: str,
    wait: QuotaWait,
    machine: str,
    captured_at: datetime,
    state: TimbreState,
    state_path: Path,
    notifier: Notifier,
    config: TickConfig,
    record_event: Callable[[dict[str, Any]], None],
    silence: SilenceStore,
) -> None:
    captured_str = format_utc_timestamp(captured_at)
    wait.notice_pending = False
    text = _quota_entry_text(pid, wait, machine, captured_at)
    if config.dry_run:
        record_event(
            {
                "ts": captured_str,
                "event": "dry_run_quota_notify_david",
                "project_id": pid,
                "kind": "quota_wait",
                "text": text,
            }
        )
    elif silence.is_silenced(pid):
        record_event(
            {
                "ts": captured_str,
                "event": "quota_notice_silenced",
                "project_id": pid,
                "kind": "quota_wait",
            }
        )
    else:
        res = _send_or_queue_david(
            state=state,
            state_path=state_path,
            notifier=notifier,
            fact_key=f"quota_enter:{pid}:{wait.source_turn_id}",
            text=text,
            now_dt=captured_at,
            kind="quota_wait",
            project_id=pid,
        )
        if res.ok:
            wait.david_notified_at = captured_at
            state.hourly_sends.setdefault(pid, []).append(captured_str)
            record_event(
                {
                    "ts": captured_str,
                    "event": "notified_david",
                    "project_id": pid,
                    "kind": "quota_wait",
                }
            )
        else:
            record_event(
                {
                    "ts": captured_str,
                    "event": "notify_david_failed",
                    "project_id": pid,
                    "kind": "quota_wait",
                    "detail": res.detail,
                }
            )


def _apply_quota_waits(
    *,
    state: TimbreState,
    state_path: Path,
    curr_foto: Foto,
    captured_at: datetime,
    notifier: Notifier,
    config: TickConfig,
    record_event: Callable[[dict[str, Any]], None],
    silence: SilenceStore,
    runner: CommandRunner,
    ao_bin: str,
) -> tuple[set[str], list[Hecho]]:
    """Resolve the current incident before deciding whether the project can wake."""
    blocked: set[str] = set()
    quota_back: list[Hecho] = []
    captured_str = format_utc_timestamp(captured_at)
    timeline = _quota_timeline(curr_foto)

    for pid in dict.fromkeys((*state.quota_wait, *timeline)):
        if config.only_projects is not None and pid not in config.only_projects:
            continue
        wait = state.quota_wait.get(pid)
        had_wait = wait is not None
        turns = timeline.get(pid, [])
        completions = [(at, turn) for at, _, turn in turns if turn.state == "completed"]
        latest_healthy = completions[-1][0] if completions else None
        ignored = set(state.ignored_failed_turns.get(pid, ()))
        failures = [
            (at, session, turn)
            for at, session, turn in turns
            if turn.state == "failed" and turn.id not in ignored
        ]
        active = [item for item in failures if latest_healthy is None or item[0] > latest_healthy]
        if latest_healthy is not None:
            active_ids = {turn.id for _, _, turn in active}
            # Retire every visible failure already answered by a completion, even
            # when it was never observed alone and even if the completion later ages out.
            ignored.update(turn.id for _, _, turn in failures if turn.id not in active_ids)
            if wait is not None and latest_healthy > wait.since:
                healthy = next(turn for at, turn in completions if at > wait.since)
                ignored.update(
                    turn_id
                    for turn_id in (*wait.seen_turn_ids, wait.source_turn_id)
                    if turn_id and turn_id not in active_ids
                )
                del state.quota_wait[pid]
                wait = None
                record_event(
                    {
                        "ts": captured_str,
                        "event": "quota_wait_exit",
                        "project_id": pid,
                        "reason": "healthy_turn",
                        "turn_id": healthy.id,
                    }
                )
            if ignored:
                state.ignored_failed_turns[pid] = sorted(ignored)

        if wait is None:
            # Ignore stale failures at entry. For projects without a saved
            # incident, a later running turn with output also rules out a wait.
            active = [
                (at, session, turn)
                for at, session, turn in active
                if captured_at - at <= timedelta(hours=6)
                and (had_wait or not _resumed_after_failure(session, at))
            ]
        stop: ProviderStop | None = None
        stop_session: SessionSnapshot | None = None
        resume_source = None
        newest_unknown: tuple[ProviderStop, SessionSnapshot, tuple[datetime, str]] | None = None
        for failed_at, session, turn in reversed(active):
            # Money outranks everything: only David can clear a balance, so an hour
            # from another provider would promise a return that cannot happen.
            # Otherwise the newest failure that prints an hour names the reason, and
            # a spent hour still counts as evidence of which kind it was.
            candidate = classify_provider_stop(turn.error, failed_at=None)
            if candidate is None:
                continue
            if candidate.kind is ProviderStopKind.BALANCE:
                stop, stop_session, resume_source = candidate, session, (failed_at, turn.id)
                break
            if candidate.kind is ProviderStopKind.QUOTA_WITH_TIME:
                stop, stop_session, resume_source = candidate, session, (failed_at, turn.id)
                break
            if newest_unknown is None:
                newest_unknown = (candidate, session, (failed_at, turn.id))
        if stop is None and newest_unknown is not None:
            stop, stop_session, resume_source = newest_unknown

        if active:
            _, session, turn = active[-1]
            entered = wait is None
            if wait is None:
                since, source_session, source_turn = active[0]
                kind = stop.kind if stop is not None else ProviderStopKind.UNKNOWN
                provider = stop.provider if stop is not None else None
                default_provider = None
                if kind is ProviderStopKind.BALANCE and provider is None:
                    default_provider = _project_default_provider(
                        runner, ao_bin, pid, (stop_session or session).role
                    )
                wait = QuotaWait(
                    since=since,
                    source_session_id=source_session.id,
                    source_turn_id=source_turn.id,
                    resume_at=stop.resume_at if kind is ProviderStopKind.QUOTA_WITH_TIME else None,
                    next_check=entry_next_check(kind, since, captured_at),
                    tz_label=(
                        QUOTA_TEXT_TZ_LABEL
                        if kind is ProviderStopKind.QUOTA_WITH_TIME
                        else NO_HOUR_LABEL
                    ),
                    error_excerpt=(source_turn.error or "")[:200],
                    notice_pending=True,
                    kind=kind,
                    provider=provider,
                    default_provider=default_provider,
                )
                if wait.resume_at is not None:
                    wait.resume_source = resume_source
                    # A first hour already spent means this tick is the first touch.
                    wait.next_check = max(wait.resume_at, captured_at)
                state.quota_wait[pid] = wait
                state.unanswered_streak[pid] = 0
                state.last_alert_check.pop(pid, None)

            new_ids = [turn.id for _, _, turn in active if turn.id not in wait.seen_turn_ids]
            wait.seen_turn_ids.extend(new_ids)
            # A later failure that knows less never downgrades the wait: a retry
            # without an hour is expected, and it must not reschedule the cadence.
            kind_changed = stop is not None and supersedes(stop.kind, wait.kind)
            adopted_hour = False
            if kind_changed:
                # The blocker changed under the same wait. Only money wakes David
                # again: a quota hour that moved is not news he can act on.
                wait.kind = stop.kind
                wait.provider = stop.provider
                wait.default_provider = None
                if stop.kind is ProviderStopKind.BALANCE and wait.provider is None:
                    wait.default_provider = _project_default_provider(
                        runner, ao_bin, pid, (stop_session or session).role
                    )
                wait.resume_at = None
                wait.resume_source = None
                wait.tz_label = NO_HOUR_LABEL
                wait.next_check = entry_next_check(stop.kind, captured_at, captured_at)
                if stop.kind is ProviderStopKind.BALANCE:
                    wait.notice_pending = True
                record_event(
                    {
                        "ts": captured_str,
                        "event": "quota_wait_kind",
                        "project_id": pid,
                        "kind": stop.kind.value,
                        "provider": stop.provider,
                    }
                )
            if (
                stop is not None
                and stop.kind is ProviderStopKind.QUOTA_WITH_TIME
                and stop.resume_at is not None
                and resume_source is not None
                and (
                    wait.resume_source is None
                    or resume_source > wait.resume_source
                    or (resume_source == wait.resume_source and stop.resume_at != wait.resume_at)
                )
            ):
                adopted_hour = True
                wait.resume_source = resume_source
                wait.resume_at = stop.resume_at
                wait.tz_label = QUOTA_TEXT_TZ_LABEL
                if stop.resume_at >= captured_at or wait.probe_seq == 0:
                    wait.next_check = max(stop.resume_at, captured_at)
            if entered or new_ids or adopted_hour or kind_changed:
                record_event(
                    {
                        "ts": captured_str,
                        "event": "quota_wait_enter" if entered else "quota_wait_update",
                        "project_id": pid,
                        "session_id": session.id,
                        "turn_id": turn.id,
                        "kind": wait.kind.value,
                        "provider": wait.provider,
                        "default_provider": wait.default_provider,
                        "resume_at": (
                            format_utc_timestamp(wait.resume_at)
                            if wait.resume_at is not None else None
                        ),
                        "tz": wait.tz_label,
                    }
                )

        if wait is None:
            continue
        blocked.add(pid)
        orch = _find_live_orchestrator(curr_foto.sessions, pid)
        if wait.notice_pending:
            _notify_quota_entry(
                pid=pid,
                wait=wait,
                machine=curr_foto.machine,
                captured_at=captured_at,
                state=state,
                state_path=state_path,
                notifier=notifier,
                config=config,
                record_event=record_event,
                silence=silence,
            )
        if config.dry_run:
            record_event(
                {
                    "ts": captured_str,
                    "event": "dry_run_quota_hold",
                    "project_id": pid,
                    "resume_at": (
                        format_utc_timestamp(wait.resume_at) if wait.resume_at is not None else None
                    ),
                    "next_check": format_utc_timestamp(wait.next_check),
                }
            )
        if captured_at < wait.next_check or orch is None:
            continue
        quota_back.append(
            Hecho(
                kind="Q_quota_back",
                project_id=pid,
                target="orchestrator",
                orchestrator_id=orch.id,
                fact_key=_quota_probe_key(pid, wait),
                detected_at=captured_at,
                summary=probe_summary(wait.kind, wait.provider),
            )
        )

    return blocked, quota_back


def _finalize_quota_backs(
    state: TimbreState,
    record_event: Callable[[dict[str, Any]], None],
    captured_str: str,
    *,
    only_projects: frozenset[str] | None = None,
) -> None:
    """Advance a delivered probe 15 minutes; the incident closes on a healthy turn.

    Delivery proves the coordinator heard, not that the quota returned. Closing the
    wait here opened a new incident on the next failed retry, which is how one
    incident sent eight Telegram notices on 2026-11-24.
    """
    captured_at = parse_utc_timestamp(captured_str)
    for pid, wait in list(state.quota_wait.items()):
        if only_projects is not None and pid not in only_projects:
            continue
        key = _quota_probe_key(pid, wait)
        if state.sent_keys.get(key, {}).get("status") != "sent":
            continue
        wait.probe_seq += 1
        wait.next_check = next_check_after_probe(wait.kind, captured_at, wait.resume_at)
        record_event(
            {
                "ts": captured_str,
                "event": "quota_wait_probe_sent",
                "project_id": pid,
                "turn_id": wait.source_turn_id,
                "probe_seq": wait.probe_seq,
                "next_check": format_utc_timestamp(wait.next_check),
            }
        )


def _merge_last_foto(
    prev_foto: Foto | None,
    curr_foto: Foto,
    *,
    only_projects: frozenset[str] | None,
    deferred_ci_prs: set[tuple[str, int]],
    failed_gh_repos: set[str],
    paused_project_ids: frozenset[str] = frozenset(),
    unannounced_worker_ids: frozenset[str] = frozenset(),
) -> Foto:
    if prev_foto is None:
        return curr_foto

    project_repo_lower: dict[str, str] = {
        p.id: p.github_repo.lower()
        for p in (*prev_foto.projects, *curr_foto.projects)
        if p.github_repo
    }
    failed_project_ids: set[str] = {
        pid
        for pid, repo_lower in project_repo_lower.items()
        if repo_lower in failed_gh_repos
    }

    def keep_prev_for_project(pid: str) -> bool:
        if only_projects is not None and pid not in only_projects:
            return True
        if pid in paused_project_ids:
            return True
        return pid in failed_project_ids

    # A known session stays known while its project cannot be read: a gap may name it,
    # or its id may be the unreadable part, so the project's gap alone must keep it.
    current_ids = {s.id for s in curr_foto.sessions}
    unread_projects = curr_foto.unread_projects()
    unread_known = {
        s.id
        for s in prev_foto.sessions
        if s.id not in current_ids
        and (s.id in curr_foto.unreadable_session_ids() or s.project_id in unread_projects)
    }

    prev_prs_by_key: dict[tuple[str, int], PrSnapshot] = {
        (pr.project_id, pr.number): pr for pr in prev_foto.open_prs
    }

    merged_prs: list[PrSnapshot] = []
    seen_keys: set[tuple[str, int]] = set()

    for pr in prev_foto.open_prs:
        if keep_prev_for_project(pr.project_id):
            key = (pr.project_id, pr.number)
            if key not in seen_keys:
                merged_prs.append(pr)
                seen_keys.add(key)

    for pr in curr_foto.open_prs:
        if keep_prev_for_project(pr.project_id):
            continue
        key = (pr.project_id, pr.number)
        if key in seen_keys:
            continue
        if key in deferred_ci_prs and key in prev_prs_by_key:
            # Keep the pending -> done edge alive on the head that exists now, so a
            # head pushed while the notice waited is discarded instead of reported.
            merged_prs.append(replace(pr, ci_state=prev_prs_by_key[key].ci_state))
        else:
            merged_prs.append(pr)
        seen_keys.add(key)

    return Foto(
        schema_version=curr_foto.schema_version,
        machine=curr_foto.machine,
        ao_version=curr_foto.ao_version,
        captured_at=curr_foto.captured_at,
        projects=curr_foto.projects,
        # A new worker whose F9 notice has not gone out stays out of the Foto, so
        # the next tick still sees it as new instead of losing the notice. A known
        # session whose item could not be read this tick stays known, so reading it
        # again is not a new worker.
        sessions=tuple(
            session
            for session in curr_foto.sessions
            if session.id not in unannounced_worker_ids
        )
        + tuple(session for session in prev_foto.sessions if session.id in unread_known),
        reviews=curr_foto.reviews,
        open_prs=tuple(merged_prs),
        gh_errors=curr_foto.gh_errors,
        failed_gh_repos=curr_foto.failed_gh_repos,
        pending_reports=curr_foto.pending_reports,
        reports_error=curr_foto.reports_error,
        gaps=curr_foto.gaps,
    )


def _retry_pending_david_alerts(
    *,
    state: TimbreState,
    state_path: Path,
    notifier: Notifier,
    now_dt: datetime,
    config: TickConfig,
    record_event: Callable[[dict[str, Any]], None],
    skip_kinds: frozenset[str] = frozenset(),
    only_kinds: frozenset[str] | None = None,
    blocked_pids: frozenset[str] = frozenset(),
    quota_notice_projects: frozenset[str] = frozenset(),
    silenced_pids: frozenset[str] = frozenset(),
) -> bool:
    """Retry queued David alerts, optionally split by kind and quota-blocked project."""
    if config.dry_run or not state.pending_david_alerts:
        return False
    remaining: list[dict[str, Any]] = []
    changed = False
    for item in state.pending_david_alerts:
        item_pid = item.get("project_id")
        kind = item.get("kind")
        if (
            config.only_projects is not None
            and isinstance(item_pid, str)
            and item_pid not in config.only_projects
        ):
            remaining.append(item)
            continue
        if kind in skip_kinds:
            remaining.append(item)
            continue
        if only_kinds is not None and kind not in only_kinds:
            remaining.append(item)
            continue
        if kind == "quota_wait" and (
            not isinstance(item_pid, str) or item_pid not in quota_notice_projects
        ):
            remaining.append(item)
            continue
        fk = str(item.get("fact_key", ""))
        text = str(item.get("text", ""))
        if not fk or not text:
            changed = True
            continue
        if isinstance(item_pid, str) and item_pid in blocked_pids:
            changed = True
            record_event(
                {
                    "ts": format_utc_timestamp(now_dt),
                    "event": "david_alert_dropped_quota_wait",
                    "fact_key": fk,
                    "project_id": item_pid,
                    "kind": kind,
                }
            )
            continue
        if isinstance(item_pid, str) and item_pid in silenced_pids:
            changed = True
            record_event(
                {
                    "ts": format_utc_timestamp(now_dt),
                    "event": "david_alert_dropped_silenced",
                    "fact_key": fk,
                    "project_id": item_pid,
                    "kind": kind,
                }
            )
            continue
        res = notifier(text)
        if res.ok:
            state.sent_keys[fk] = {
                "status": "sent",
                "updated_at": format_utc_timestamp(now_dt),
                "target": "david",
                "kind": kind or "retry",
            }
            if kind in ("waiting_input_activity", "unknown_activity"):
                state.notified_nonstandard[fk] = format_utc_timestamp(now_dt)
            changed = True
            record_event(
                {
                    "ts": format_utc_timestamp(now_dt),
                    "event": "david_retry_sent",
                    "fact_key": fk,
                    "project_id": item_pid,
                }
            )
        else:
            remaining.append(item)
            record_event(
                {
                    "ts": format_utc_timestamp(now_dt),
                    "event": "david_retry_failed",
                    "fact_key": fk,
                    "project_id": item_pid,
                    "detail": res.detail,
                }
            )
    if changed:
        state.pending_david_alerts = remaining
        state.save(state_path)
    return changed


def _idle_spell_for(
    notice: Notice,
    sessions_by_id: Mapping[str, SessionSnapshot],
) -> dict[str, str]:
    """Return the idle spell each cut in this notice speaks for, at send time."""
    spell: dict[str, str] = {}
    for hecho in notice.facts:
        if hecho.kind != "F7_turn_cut" or not hecho.session_id:
            continue
        session = sessions_by_id.get(hecho.session_id)
        if session is not None:
            spell[hecho.session_id] = format_utc_timestamp(session.last_activity_at)
    return spell


def _f1_baseline_for(
    notice: Notice,
    sessions_by_id: Mapping[str, SessionSnapshot],
    orch: SessionSnapshot,
) -> dict[str, dict[str, str]]:
    """Return, per F9 key, the idle spell it found and the coordinator before the wake."""
    baseline: dict[str, dict[str, str]] = {}
    for hecho in notice.facts:
        if hecho.kind != "F9_worker_new" or not hecho.session_id:
            continue
        worker = sessions_by_id.get(hecho.session_id)
        if worker is not None and worker.activity == "idle":
            baseline[hecho.fact_key] = {
                "idle_at": format_utc_timestamp(worker.last_activity_at),
                "orch_last_at": format_utc_timestamp(orch.last_activity_at),
            }
    return baseline


def _f1_baselines(
    state: TimbreState,
    sessions: Sequence[SessionSnapshot],
) -> dict[str, datetime]:
    """Measure F1 from before the F9 wake while the wake is all that moved the coordinator.

    The wake moves the coordinator past a worker that was already idle, which would
    end that spell's F1 episode before it ever sounded. The baseline holds only for
    the coordinator that heard the F9, and only until it begins a turn other than
    the first one after the notice; that wake turn is pinned in the F9 record.
    """
    baselines: dict[str, datetime] = {}
    for session in sessions:
        if session.role != "worker":
            continue
        entry = state.sent_keys.get(f9_fact_key(session.project_id, session.id), {})
        found = entry.get("f1_baseline")
        if entry.get("status") != "sent" or not isinstance(found, dict):
            continue
        if found.get("idle_at") != format_utc_timestamp(session.last_activity_at):
            continue
        orch = _find_live_orchestrator(sessions, session.project_id)
        if orch is not None and orch.id != entry.get("orch_id"):
            entry.pop("f1_baseline", None)
        if orch is None or orch.id != entry.get("orch_id"):
            continue
        try:
            sent_at = parse_utc_timestamp(str(entry.get("updated_at")))
            orch_last_at = parse_utc_timestamp(str(found.get("orch_last_at")))
        except ValueError:
            continue
        turns_after = sorted(
            {
                (turn.started_at, turn.id)
                for turn in (
                    orch.last_turn,
                    orch.open_turn,
                    *orch.completed_turns,
                    *orch.failed_turns,
                )
                if turn is not None and turn.started_at >= sent_at
            }
        )
        if turns_after and "wake_turn_id" not in found:
            found["wake_turn_id"] = turns_after[0][1]
        if any(turn_id != found.get("wake_turn_id") for _, turn_id in turns_after):
            entry.pop("f1_baseline", None)
            continue
        baselines[session.id] = orch_last_at
    return baselines


def _unannounced_workers(
    prev_foto: Foto | None,
    curr_foto: Foto,
    state: TimbreState,
) -> frozenset[str]:
    """Live workers new since the previous Foto whose F9 has not gone out.

    Whatever held the notice back (a busy or missing coordinator, a quota wait, a
    failed send), the worker stays new until it is announced or it ends.
    """
    if prev_foto is None:
        return frozenset()
    known = {session.id for session in prev_foto.sessions}
    return frozenset(
        session.id
        for session in curr_foto.sessions
        if session.role == "worker"
        and not session.is_terminated
        and session.id not in known
        and state.sent_keys.get(f9_fact_key(session.project_id, session.id), {}).get("status")
        != "sent"
    )


def _is_covered_idle(state: TimbreState, hecho: Hecho) -> bool:
    """Return True when a delivered cut already spoke for this idle spell."""
    if hecho.kind != "F1_worker_idle" or not hecho.session_id:
        return False
    covered = state.covered_idle.get(hecho.session_id)
    if not covered:
        return False
    return hecho.fact_key == f"f1:{hecho.project_id}:{hecho.session_id}:{covered}"


def _remember_cuts(
    hechos: Sequence[Hecho],
    *,
    state: TimbreState,
    sessions: Sequence[SessionSnapshot],
    captured_at: datetime,
    config: TickConfig,
    only_projects: frozenset[str] | None,
    record_event: Callable[[dict[str, Any]], None],
) -> tuple[Hecho, ...]:
    """Keep a cut alive until it is delivered, even if AO's window scrolls past it.

    A cut seen while the coordinator is busy is deferred, and by the next tick the
    transcript window may already omit that turn. The fact is remembered by key and
    re-emitted until it is sent or it is no longer recent.
    """
    captured_str = format_utc_timestamp(captured_at)
    seen_keys: set[str] = set()
    for hecho in hechos:
        if hecho.kind != "F7_turn_cut":
            continue
        seen_keys.add(hecho.fact_key)
        if hecho.fact_key in state.pending_cuts:
            continue
        state.pending_cuts[hecho.fact_key] = {
            "project_id": hecho.project_id,
            "orchestrator_id": hecho.orchestrator_id,
            "session_id": hecho.session_id,
            "summary": hecho.summary,
            "detected_at": format_utc_timestamp(hecho.detected_at),
            "cut_at": format_utc_timestamp(
                hecho.event_at if hecho.event_at is not None else hecho.detected_at
            ),
        }
        record_event(
            {
                "ts": captured_str,
                "event": "cut_pending",
                "project_id": hecho.project_id,
                "kind": hecho.kind,
                "fact_key": hecho.fact_key,
            }
        )

    replayed: list[Hecho] = []
    for key, entry in list(state.pending_cuts.items()):
        if state.sent_keys.get(key, {}).get("status") == "sent":
            del state.pending_cuts[key]
            continue
        if key in seen_keys:
            continue
        pid = entry.get("project_id")
        summary = entry.get("summary")
        observed_raw = entry.get("detected_at")
        if not isinstance(pid, str) or not isinstance(summary, str):
            del state.pending_cuts[key]
            continue
        cut_raw = entry.get("cut_at", observed_raw)
        try:
            cut_at = parse_utc_timestamp(str(cut_raw))
        except ValueError:
            del state.pending_cuts[key]
            continue
        if (captured_at - cut_at).total_seconds() > config.cut_fresh_seconds:
            del state.pending_cuts[key]
            record_event(
                {
                    "ts": captured_str,
                    "event": "cut_expired",
                    "project_id": pid,
                    "fact_key": key,
                }
            )
            continue
        if only_projects is not None and pid not in only_projects:
            continue
        live_orch = _find_live_orchestrator(sessions, pid)
        if live_orch is None:
            # Nobody to wake right now; the memo waits for the next tick.
            continue
        session_id = entry.get("session_id")
        replayed.append(
            Hecho(
                kind="F7_turn_cut",
                project_id=pid,
                target="orchestrator",
                orchestrator_id=live_orch.id,
                fact_key=key,
                detected_at=captured_at,
                summary=summary,
                session_id=session_id if isinstance(session_id, str) else None,
            )
        )
    if not replayed:
        return tuple(hechos)

    # A replayed cut already explains the session, so its F1 would be a second send
    # for the same stop.
    cut_sessions = {hecho.session_id for hecho in replayed if hecho.session_id}
    kept: list[Hecho] = []
    for hecho in hechos:
        if hecho.kind == "F1_worker_idle" and hecho.session_id in cut_sessions:
            # The cut is this episode's notice. Its key is covered only when the cut
            # is actually delivered (see _cover_idle_spell), so a cut that never
            # arrives cannot swallow the F1 as well.
            record_event(
                {
                    "ts": captured_str,
                    "event": "f1_replaced_by_cut",
                    "project_id": hecho.project_id,
                    "fact_key": hecho.fact_key,
                }
            )
            continue
        kept.append(hecho)
    record_event(
        {
            "ts": captured_str,
            "event": "cut_replayed",
            "fact_keys": [hecho.fact_key for hecho in replayed],
        }
    )
    return tuple([*kept, *replayed])


_GAP_REASONS: dict[str, str] = {
    "transient": "Agent Orchestrator tardó demasiado en responder",
    "missing": "una sesión desapareció mientras Timbre la leía",
    "rejected": "Agent Orchestrator rechazó la lectura por permisos",
    "contract": "Agent Orchestrator devolvió una respuesta que Timbre no entiende",
}


def _gap_drift_text(gap: ReadGap, machine: str, ao_version: str) -> str:
    friendly = _friendly_machine_name(machine)
    project = gap.project_ids[0] if gap.project_ids else None
    if gap.scope is GapScope.PROJECT:
        outcome = "Timbre dejó ese proyecto sin revisar y siguió con los demás proyectos."
    else:
        outcome = "Timbre ignoró esa sesión y siguió con los demás proyectos."
    return (
        f"Timbre en {friendly}.\n"
        f"Contrato roto con Agent Orchestrator {ao_version}: devolvió una respuesta "
        "que Timbre no entiende.\n"
        f"Proyecto: {project or 'sin determinar'}. "
        f"Sesión: {gap.session_id or 'sin determinar'}.\n"
        f"{outcome} No hace falta que hagas nada si pasa una sola vez; si se repite, "
        f"revisa la versión de Agent Orchestrator en {friendly}."
    )


def _alert_read_gaps(
    *,
    state: TimbreState,
    state_path: Path,
    notifier: Notifier,
    foto: Foto,
    config: TickConfig,
    record_event: Callable[[dict[str, Any]], None],
) -> None:
    """Record every gap; a broken contract sounds once per machine, AO version and template.

    TRANSIENT, MISSING and REJECTED gaps never sound here: the next tick reads again,
    and a project that stays unread sounds through `_alert_unreadable_projects`.
    """
    ts = format_utc_timestamp(foto.captured_at)
    announced: set[str] = set()
    for gap in foto.gaps:
        event: dict[str, Any] = {
            "ts": ts,
            "event": "read_gap",
            "scope": gap.scope.value,
            "project_ids": list(gap.project_ids),
            "session_id": gap.session_id,
            "command": gap.command,
            "fault": gap.fault,
            "detail": gap.detail,
        }
        if gap.fault == "contract":
            drift_key = timbre_keys.drift(foto.machine, foto.ao_version, gap.command)
            prior = state.sent_keys.get(drift_key)
            notified = False
            if not (
                drift_key in announced
                or (prior and prior.get("status") == "sent")
                or _has_pending_alert(state, drift_key)
            ):
                text = _gap_drift_text(gap, foto.machine, foto.ao_version)
                if config.dry_run:
                    record_event(
                        {
                            "ts": ts,
                            "event": "dry_run_notify_david",
                            "fact_key": drift_key,
                            "kind": "cli_contract_error",
                            "text": text,
                        }
                    )
                else:
                    notified = _send_or_queue_david(
                        state=state,
                        state_path=state_path,
                        notifier=notifier,
                        fact_key=drift_key,
                        text=text,
                        now_dt=foto.captured_at,
                        kind="cli_contract_error",
                        project_id=None,
                    ).ok
            announced.add(drift_key)
            event.update({"drift_key": drift_key, "notified": notified})
        record_event(event)


def _unreadable_text(project_id: str, gap: ReadGap, since: datetime, machine: str) -> str:
    friendly = _friendly_machine_name(machine)
    session = f" Sesión: {gap.session_id}." if gap.session_id else ""
    reason = _GAP_REASONS.get(gap.fault, "Timbre no pudo leerlo")
    return (
        f"Timbre en {friendly}, proyecto {project_id}.\n"
        f"Timbre no puede revisar este proyecto desde las {since.strftime('%H:%M')} UTC; "
        "los demás proyectos siguen revisándose.\n"
        f"Motivo: {reason}.{session}\n"
        f"Si sigue así, revisa Agent Orchestrator en {friendly}."
    )


def _alert_unreadable_projects(
    *,
    state: TimbreState,
    state_path: Path,
    notifier: Notifier,
    foto: Foto,
    config: TickConfig,
    silence: SilenceStore,
    record_event: Callable[[dict[str, Any]], None],
) -> None:
    """Keep `unreadable_since` per project and sound once per episode after 10 minutes.

    Any `PROJECT` gap counts, a broken contract too: the drift alert is keyed without
    the project, so a second project in a drift already reported would otherwise stay
    unread with no alert at all (plan §3.4, P1-1). Only projects inside
    `--only-project` are tracked; the episode ends on the first tick read whole.
    """
    unread = foto.unread_projects()
    ts = format_utc_timestamp(foto.captured_at)

    def in_scope(pid: str) -> bool:
        return config.only_projects is None or pid in config.only_projects

    if not config.dry_run:
        for pid in list(state.unreadable_since):
            if pid not in unread and in_scope(pid):
                del state.unreadable_since[pid]

    first_gap: dict[str, ReadGap] = {}
    for gap in foto.gaps:
        if gap.scope is GapScope.PROJECT:
            for pid in gap.project_ids:
                first_gap.setdefault(pid, gap)

    for pid in sorted(unread):
        if not in_scope(pid):
            continue
        since_raw = state.unreadable_since.get(pid)
        try:
            since = parse_utc_timestamp(since_raw) if since_raw else None
        except ValueError:
            since = None
        if since is None:
            since = foto.captured_at
            if not config.dry_run:
                state.unreadable_since[pid] = ts
        if (foto.captured_at - since).total_seconds() < UNREADABLE_ALERT_SECONDS:
            continue
        key = timbre_keys.unreadable(foto.machine, pid, since)
        prior = state.sent_keys.get(key)
        if (prior and prior.get("status") == "sent") or _has_pending_alert(state, key):
            continue
        if silence.is_silenced(pid):
            record_event(
                {"ts": ts, "event": "suppressed_silenced", "project_id": pid,
                 "kind": "project_unreadable", "fact_key": key}
            )
            continue
        text = _unreadable_text(pid, first_gap[pid], since, foto.machine)
        if config.dry_run:
            record_event(
                {"ts": ts, "event": "dry_run_notify_david", "project_id": pid,
                 "kind": "project_unreadable", "fact_key": key, "text": text}
            )
            continue
        res = _send_or_queue_david(
            state=state,
            state_path=state_path,
            notifier=notifier,
            fact_key=key,
            text=text,
            now_dt=foto.captured_at,
            kind="project_unreadable",
            project_id=pid,
        )
        event: dict[str, Any] = {
            "ts": ts,
            "event": "notified_david" if res.ok else "notify_david_failed",
            "project_id": pid,
            "kind": "project_unreadable",
            "fact_key": key,
        }
        if not res.ok:
            event["detail"] = res.detail
        record_event(event)


def run_tick(
    *,
    state_dir: Path,
    machine: str | None = None,
    runner: CommandRunner = run_subprocess,
    notifier: Notifier | None = None,
    ao_bin: str | None = None,
    gh_bin: str | None = None,
    config: TickConfig = TickConfig(),
    now: Callable[[], datetime] | None = None,
) -> TickReport:
    """Execute one idempotent, guarded Timbre tick."""
    resolved_machine = machine if machine is not None else socket.gethostname()
    # Every tick leaves the commit it ran, so production can be told apart from a
    # build folder sitting on another branch.
    commit = code_commit()
    if not config.dry_run:
        state_dir.mkdir(parents=True, exist_ok=True)

    lock_path = state_dir / "timbre.lock"
    state_path = state_dir / "state.json"
    silence_path = state_dir / "silence.json"
    last_foto_path = state_dir / "last_foto.json"
    repo_cache_path = state_dir / "repo_cache.json"
    events_path = state_dir / "events.jsonl"

    lock_ctx: Any = contextlib.nullcontext(None) if config.dry_run else PidLock(lock_path)
    with lock_ctx as lock:
        if lock is not None and not lock.acquired:
            return TickReport(
                status="busy",
                actions=(),
                hechos_count=0,
                machine=resolved_machine,
                ao_version=None,
                code_commit=commit,
            )

        now_dt = (now() if now is not None else datetime.now(timezone.utc)).astimezone(
            timezone.utc
        )
        active_notifier = notifier if notifier is not None else make_ssh_telegram_notifier()
        actions: list[dict[str, Any]] = []

        def record_event(event: dict[str, Any]) -> None:
            actions.append(event)
            if not config.dry_run:
                append_jsonl(events_path, event)

        corrupt_marker_path = state_dir / ".state_corruption_notified.json"
        try:
            state = TimbreState.load(state_path)
            silence = SilenceStore.load(silence_path)
        except StateCorruptionError as exc:
            friendly_machine = _friendly_machine_name(resolved_machine)
            alert_text = (
                f"Timbre en {friendly_machine}.\n"
                f"El archivo interno {exc.path.name} está dañado y Timbre se detuvo para no repetir avisos.\n"
                "Qué significa: en esa máquina el timbre no puede llevar la cuenta de avisos hasta que "
                "el archivo se repare.\n"
                f"Hace falta que alguien borre o repare {exc.path} y vuelva a arrancar el timbre."
            )
            fingerprint = _corrupt_file_fingerprint(exc.path)
            notified = False
            deduped = False
            if not config.dry_run:
                if _read_corruption_marker(corrupt_marker_path) == fingerprint:
                    deduped = True
                else:
                    notify_res = active_notifier(alert_text)
                    notified = notify_res.ok
                    if notified:
                        atomic_write_json(
                            corrupt_marker_path,
                            {
                                "fingerprint": fingerprint,
                                "path": str(exc.path),
                                "notified_at": format_utc_timestamp(now_dt),
                            },
                        )
            record_event(
                {
                    "ts": format_utc_timestamp(now_dt),
                    "event": "state_corruption_error",
                    "machine": resolved_machine,
                    "path": str(exc.path),
                    "detail": exc.detail,
                    "notified": notified,
                    "deduped": deduped,
                }
            )
            return TickReport(
                status="state_error",
                actions=tuple(actions),
                hechos_count=0,
                machine=resolved_machine,
                ao_version=None,
                code_commit=commit,
            )

        if not config.dry_run and corrupt_marker_path.exists():
            try:
                corrupt_marker_path.unlink()
            except OSError:
                pass

        prev_foto = load_last_foto(last_foto_path)

        # 1. Retry David alerts that do not depend on the current quota state.
        _retry_pending_david_alerts(
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            now_dt=now_dt,
            config=config,
            record_event=record_event,
            skip_kinds=frozenset({"F5_stalled_2h", "quota_wait"}),
            silenced_pids=frozenset(silence.entries),
        )

        # 2. Read current Foto
        outcome = read_foto(
            machine=resolved_machine,
            runner=runner,
            ao_bin=ao_bin,
            gh_bin=gh_bin,
            repo_cache_path=None if config.dry_run else repo_cache_path,
            now=now,
        )

        if isinstance(outcome, DaemonOffline):
            record_event(
                {
                    "ts": format_utc_timestamp(now_dt),
                    "event": "daemon_offline",
                    "machine": resolved_machine,
                    "reason": outcome.reason,
                }
            )
            return TickReport(
                status="daemon_offline",
                actions=tuple(actions),
                hechos_count=0,
                machine=resolved_machine,
                ao_version=None,
                code_commit=commit,
            )

        if isinstance(outcome, CliContractError):
            # Every contract error that stops the read comes from a global command,
            # whose template is the command itself: the key is the one it always was.
            drift_key = timbre_keys.drift(resolved_machine, outcome.ao_version, outcome.command)
            prior = state.sent_keys.get(drift_key)
            notified = False
            friendly_machine = _friendly_machine_name(resolved_machine)
            alert_text = (
                f"Timbre en {friendly_machine}.\n"
                f"Contrato roto con Agent Orchestrator {outcome.ao_version}: devolvió una respuesta "
                "que Timbre no entiende y este ciclo se detuvo.\n"
                f"Proyecto: {outcome.project_id or 'sin determinar'}. "
                f"Sesión: {outcome.session_id or 'sin determinar'}.\n"
                "Significa que ese ciclo no pudo revisar el estado; los demás ciclos siguen. "
                "No hace falta que hagas nada si pasa una sola vez; si se repite, revisa la versión "
                f"de Agent Orchestrator en {friendly_machine}."
            )
            if not (prior and prior.get("status") == "sent"):
                if config.dry_run:
                    record_event(
                        {
                            "ts": format_utc_timestamp(now_dt),
                            "event": "dry_run_notify_david",
                            "fact_key": drift_key,
                            "kind": "cli_contract_error",
                            "text": alert_text,
                        }
                    )
                elif not _has_pending_alert(state, drift_key):
                    state.cleanup(now_dt)
                    res = _send_or_queue_david(
                        state=state,
                        state_path=state_path,
                        notifier=active_notifier,
                        fact_key=drift_key,
                        text=alert_text,
                        now_dt=now_dt,
                        kind="cli_contract_error",
                        project_id=None,
                    )
                    notified = res.ok

            record_event(
                {
                    "ts": format_utc_timestamp(now_dt),
                    "event": "cli_contract_error",
                    "machine": resolved_machine,
                    "ao_version": outcome.ao_version,
                    "command": outcome.command,
                    "detail": outcome.detail,
                    "drift_key": drift_key,
                    "notified": notified,
                }
            )
            return TickReport(
                status="cli_contract_error",
                actions=tuple(actions),
                hechos_count=0,
                machine=resolved_machine,
                ao_version=outcome.ao_version,
                code_commit=commit,
            )

        assert isinstance(outcome, FotoOk)
        curr_foto = outcome.foto
        captured_at = curr_foto.captured_at
        captured_str = format_utc_timestamp(captured_at)
        state.cleanup(captured_at)

        _alert_read_gaps(
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            foto=curr_foto,
            config=config,
            record_event=record_event,
        )
        _alert_unreadable_projects(
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            foto=curr_foto,
            config=config,
            silence=silence,
            record_event=record_event,
        )
        if curr_foto.unread_projects():
            # From here on the tick acts only on the projects read whole, by the same
            # path `--only-project` takes (plan §3.4).
            config = replace(
                config,
                only_projects=_ProcessedProjects(config.only_projects, curr_foto.unread_projects()),
            )

        if curr_foto.reports_error:
            # A read that fails leaves F8 blind. Say it instead of pretending the
            # coordinator has no report waiting.
            record_event(
                {
                    "ts": captured_str,
                    "event": "reports_unreadable",
                    "detail": curr_foto.reports_error,
                }
            )

        for session in curr_foto.sessions:
            if session.is_terminated or session.activity not in ("waiting_input", "unknown"):
                continue
            if config.only_projects is not None and session.project_id not in config.only_projects:
                continue
            if silence.is_silenced(session.project_id):
                record_event(
                    {
                        "ts": format_utc_timestamp(now_dt),
                        "event": "suppressed_silenced",
                        "project_id": session.project_id,
                        "session_id": session.id,
                        "kind": f"{session.activity}_activity",
                    }
                )
                continue
            _alert_nonstandard_session(
                state=state,
                state_path=state_path,
                notifier=active_notifier,
                session=session,
                machine=resolved_machine,
                now_dt=now_dt,
                config=config,
                record_event=record_event,
            )

        # Retry queued quota notices only after confirming the coordinator is live.
        _retry_pending_david_alerts(
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            now_dt=now_dt,
            config=config,
            record_event=record_event,
            only_kinds=frozenset({"quota_wait"}),
            quota_notice_projects=frozenset(
                session.project_id
                for session in curr_foto.sessions
                if session.role == "orchestrator" and not session.is_terminated
            ),
            silenced_pids=frozenset(silence.entries),
        )

        # 3. Resolve quota before any normal activity alert.
        resolved_ao = ao_bin if ao_bin is not None else (resolve_ao_binary() or "ao")
        blocked_pids, quota_back = _apply_quota_waits(
            state=state,
            state_path=state_path,
            curr_foto=curr_foto,
            captured_at=captured_at,
            notifier=active_notifier,
            config=config,
            record_event=record_event,
            silence=silence,
            runner=runner,
            ao_bin=resolved_ao,
        )

        _retry_pending_david_alerts(
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            now_dt=now_dt,
            config=config,
            record_event=record_event,
            only_kinds=frozenset({"F5_stalled_2h"}),
            blocked_pids=frozenset(blocked_pids),
            silenced_pids=frozenset(silence.entries),
        )

        # 4. Wake confirmation: only a turn that started after the notice and completed
        for pid, rec in list(state.last_alert_check.items()):
            if config.only_projects is not None and pid not in config.only_projects:
                continue
            if pid in blocked_pids:
                # A quota probe is answered by a healthy turn, which also closes the
                # incident. Keep the check: discarding it here would lose the wake.
                continue
            orch = _find_live_orchestrator(
                curr_foto.sessions,
                pid,
                preferred_id=rec.get("orch_id") if isinstance(rec.get("orch_id"), str) else None,
            )
            if orch is None:
                continue
            try:
                sent_at = parse_utc_timestamp(str(rec["sent_at"]))
            except (KeyError, ValueError):
                continue
            turn = orch.last_turn
            if turn is None or turn.started_at < sent_at:
                continue
            if turn.state == "completed":
                finished_at = turn.completed_at or orch.last_activity_at
                wake_latency_s = int((finished_at - sent_at).total_seconds())
                if not config.dry_run:
                    state.unanswered_streak[pid] = 0
                    del state.last_alert_check[pid]
                record_event(
                    {
                        "ts": captured_str,
                        "event": "wake_confirmed",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "fact_key": rec.get("fact_key"),
                        "turn_id": turn.id,
                        "wake_latency_s": wake_latency_s,
                    }
                )
            elif turn.state == "failed":
                if not config.dry_run:
                    del state.last_alert_check[pid]
                record_event(
                    {
                        "ts": captured_str,
                        "event": (
                            "wake_failed_quota"
                            if is_quota_error(turn.error)
                            else "wake_failed"
                        ),
                        "project_id": pid,
                        "orch_id": orch.id,
                        "fact_key": rec.get("fact_key"),
                        "turn_id": turn.id,
                        "detail": (turn.error or "")[:200],
                    }
                )

        # 5. Run pure detector and apply project filter
        detection = detect_with_held(
            prev_foto,
            curr_foto,
            config=DetectorConfig(
                worker_idle_seconds=config.idle_seconds,
                worker_stall_seconds=config.stall_seconds,
                cut_turn_fresh_seconds=config.cut_fresh_seconds,
            ),
            f1_baselines=_f1_baselines(state, curr_foto.sessions),
        )
        hechos = detection.hechos
        if config.only_projects is not None:
            hechos = tuple(h for h in hechos if h.project_id in config.only_projects)
        hechos = _remember_cuts(
            hechos,
            state=state,
            sessions=curr_foto.sessions,
            captured_at=captured_at,
            config=config,
            only_projects=config.only_projects,
            record_event=record_event,
        )
        if blocked_pids:
            kept: list[Hecho] = []
            for hecho in hechos:
                if hecho.project_id in blocked_pids and hecho.kind != "F4_orch_terminated":
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "suppressed_quota_wait",
                            "project_id": hecho.project_id,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                        }
                    )
                else:
                    kept.append(hecho)
            hechos = tuple(kept)
        hechos = hechos + tuple(quota_back)

        deferred_ci_prs: set[tuple[str, int]] = {
            pr
            for pr in detection.held_ci_prs
            if config.only_projects is None or pr[0] in config.only_projects
        }
        nonstandard_pids = {
            session.project_id
            for session in curr_foto.sessions
            if session.role == "orchestrator"
            and not session.is_terminated
            and session.activity in ("waiting_input", "unknown")
            and (config.only_projects is None or session.project_id in config.only_projects)
        }
        if nonstandard_pids:
            kept_nonstandard: list[Hecho] = []
            for hecho in hechos:
                if hecho.project_id in nonstandard_pids and hecho.target == "orchestrator":
                    ci_pr = _extract_f2_ci_pr(hecho)
                    if ci_pr is not None:
                        deferred_ci_prs.add(ci_pr)
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "deferred_nonstandard_activity",
                            "project_id": hecho.project_id,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                        }
                    )
                else:
                    kept_nonstandard.append(hecho)
            hechos = tuple(kept_nonstandard)

        guard = ActionGuard(curr_foto.sessions)
        sessions_by_id = {s.id: s for s in curr_foto.sessions}
        streak_incremented_this_tick: set[str] = set()
        for held_pid, held_pr in sorted(deferred_ci_prs):
            record_event(
                {
                    "ts": captured_str,
                    "event": "held_ci_done",
                    "project_id": held_pid,
                    "pr": held_pr,
                }
            )

        # 5. Drop silenced and already-sent facts, then send one notice per quiet occasion
        pending_hechos: list[Hecho] = []
        recovery_cids: dict[str, str] = {}
        for hecho in hechos:
            if silence.is_silenced(hecho.project_id):
                record_event(
                    {
                        "ts": captured_str,
                        "event": "suppressed_silenced",
                        "project_id": hecho.project_id,
                        "kind": hecho.kind,
                        "fact_key": hecho.fact_key,
                    }
                )
                continue
            if _is_covered_idle(state, hecho):
                record_event(
                    {
                        "ts": captured_str,
                        "event": "f1_covered_by_cut",
                        "project_id": hecho.project_id,
                        "kind": hecho.kind,
                        "fact_key": hecho.fact_key,
                    }
                )
                continue
            prior = state.sent_keys.get(hecho.fact_key)
            if prior and prior.get("status") == "sent":
                continue
            if prior and prior.get("status") == "pending_send":
                recovery_cids[hecho.fact_key] = str(
                    prior.get("client_message_id")
                    or fact_client_message_id(hecho.fact_key)
                )
            pending_hechos.append(hecho)

        # A notice already going out for this worker tells the coordinator to read the
        # same transcript. It covers the report only while that notice is unsent, and
        # it carries the report's key so the report never sounds again on its own.
        covered_f8: dict[str, list[str]] = {}
        covered_sessions = {
            hecho.session_id
            for hecho in pending_hechos
            if hecho.kind in ("F1_worker_idle", "F6_worker_hung", "F7_turn_cut")
            and hecho.session_id is not None
        }
        if covered_sessions:
            kept_hechos: list[Hecho] = []
            for hecho in pending_hechos:
                if hecho.kind == "F8_worker_report" and hecho.session_id in covered_sessions:
                    covered_f8.setdefault(hecho.session_id, []).append(hecho.fact_key)
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "f8_covered_by_notice",
                            "project_id": hecho.project_id,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                        }
                    )
                    continue
                kept_hechos.append(hecho)
            pending_hechos = kept_hechos

        for notice, recovery_cid in _plan_notices(pending_hechos, recovery_cids):
            pid = notice.project_id
            kind_label = notice.kind_label
            notice_key = notice.fact_key
            if silence.is_silenced(pid):
                # Silenced earlier in this same tick by an escalation: one escalation per
                # project, and its remaining notices wait like any silenced fact (B4).
                record_event(
                    {
                        "ts": captured_str,
                        "event": "suppressed_silenced",
                        "project_id": pid,
                        "kind": kind_label,
                        "fact_key": notice_key,
                    }
                )
                continue
            notice_ci_prs = tuple(
                pr
                for pr in (_extract_f2_ci_pr(hecho) for hecho in notice.facts)
                if pr is not None
            )

            if notice.target == "david":
                alert_text = _format_david_hecho_message(notice.lead, curr_foto.machine)
                if config.dry_run:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "dry_run_notify_david",
                            "project_id": pid,
                            "kind": kind_label,
                            "fact_key": notice_key,
                            "text": alert_text,
                        }
                    )
                    continue

                if _has_pending_alert(state, notice_key):
                    continue

                res = _send_or_queue_david(
                    state=state,
                    state_path=state_path,
                    notifier=active_notifier,
                    fact_key=notice_key,
                    text=alert_text,
                    now_dt=captured_at,
                    kind=kind_label,
                    project_id=pid,
                )
                if res.ok:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "notified_david",
                            "project_id": pid,
                            "kind": kind_label,
                            "fact_key": notice_key,
                        }
                    )
                else:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "notify_david_failed",
                            "project_id": pid,
                            "kind": kind_label,
                            "fact_key": notice_key,
                            "detail": res.detail,
                        }
                    )
                continue

            # Target is orchestrator
            orch = sessions_by_id.get(notice.orchestrator_id or "")
            if orch is None:
                continue

            if orch.activity != "idle":
                event_name = (
                    "deferred_active" if orch.activity == "active" else "deferred_not_idle"
                )
                ev: dict[str, Any] = {
                    "ts": captured_str,
                    "event": event_name,
                    "project_id": pid,
                    "orch_id": orch.id,
                    "kind": kind_label,
                    "fact_key": notice_key,
                }
                if event_name == "deferred_not_idle":
                    ev["activity"] = orch.activity
                record_event(ev)
                deferred_ci_prs.update(notice_ci_prs)
                continue

            cutoff = captured_at - timedelta(minutes=60)
            recent = [
                raw
                for raw in state.hourly_sends.get(pid, [])
                if _safe_ts_after(raw, cutoff)
            ]
            state.hourly_sends[pid] = recent
            if config.rate_cap_per_hour > 0 and len(recent) >= config.rate_cap_per_hour:
                reason = f"rate_cap_{config.rate_cap_per_hour}_per_hour"
                friendly_machine = _friendly_machine_name(curr_foto.machine)
                esc_text = (
                    f"Timbre en {friendly_machine}, proyecto {pid}.\n"
                    f"Se alcanzaron {len(recent)} de {config.rate_cap_per_hour} avisos en 60 minutos. "
                    f"Pausé los envíos y se reanudan solos cuando pase la hora. No necesitas hacer nada."
                )
                if config.dry_run:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "dry_run_rate_limited",
                            "project_id": pid,
                            "orch_id": orch.id,
                            "kind": kind_label,
                            "fact_key": notice_key,
                            "reason": reason,
                        }
                    )
                    continue

                window_anchor = min(recent)
                cap_key = f"rate_cap:{pid}:{window_anchor}"
                prior_cap = state.sent_keys.get(cap_key)
                notified = False
                if not (prior_cap and prior_cap.get("status") == "sent") and not _has_pending_alert(
                    state, cap_key
                ):
                    notify_res = _send_or_queue_david(
                        state=state,
                        state_path=state_path,
                        notifier=active_notifier,
                        fact_key=cap_key,
                        text=esc_text,
                        now_dt=captured_at,
                        kind="rate_limited",
                        project_id=pid,
                    )
                    notified = notify_res.ok

                record_event(
                    {
                        "ts": captured_str,
                        "event": "rate_limited",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "kind": kind_label,
                        "fact_key": notice_key,
                        "reason": reason,
                        "notified": notified,
                    }
                )
                deferred_ci_prs.update(notice_ci_prs)
                continue

            keys = tuple(hecho.fact_key for hecho in notice.facts)
            keys += tuple(
                key
                for hecho in notice.facts
                if hecho.kind in ("F1_worker_idle", "F6_worker_hung", "F7_turn_cut")
                for key in covered_f8.get(hecho.session_id or "", ())
            )
            if recovery_cid is not None:
                cid = recovery_cid
                covered = tuple(
                    state.sent_keys.get(keys[0], {}).get("covered") or keys
                )
                argv = guard.build_ao_send_argv(
                    resolved_ao,
                    orch.id,
                    "",
                    client_message_id=cid,
                    recover_only=True,
                )
                if config.dry_run:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "dry_run_recover_only",
                            "project_id": pid,
                            "orch_id": orch.id,
                            "kind": kind_label,
                            "fact_key": notice_key,
                            "client_message_id": cid,
                            "argv": argv,
                        }
                    )
                    continue

                recorded = state.sent_keys.get(keys[0], {}).get("covered_idle")
                res = run_guarded(runner, argv, AO_SEND_TIMEOUT_SECONDS, scope="send")
                if res.returncode == 0:
                    for key in covered:
                        baseline_found = state.sent_keys.get(key, {}).get("f1_baseline")
                        state.sent_keys[key] = {
                            "status": "sent",
                            "updated_at": captured_str,
                            "client_message_id": cid,
                            "orch_id": orch.id,
                        }
                        if baseline_found is not None:
                            state.sent_keys[key]["f1_baseline"] = baseline_found
                    if isinstance(recorded, Mapping):
                        for session_id, spell_at in recorded.items():
                            if isinstance(session_id, str) and isinstance(spell_at, str):
                                state.covered_idle[session_id] = spell_at
                    state.hourly_sends.setdefault(pid, []).append(captured_str)
                    state.last_alert_check[pid] = {
                        "orch_last_at": format_utc_timestamp(orch.last_activity_at),
                        "fact_key": notice_key,
                        "sent_at": captured_str,
                        "orch_id": orch.id,
                    }
                    if pid not in streak_incremented_this_tick and kind_label != "Q_quota_back":
                        state.unanswered_streak[pid] = state.unanswered_streak.get(pid, 0) + 1
                        streak_incremented_this_tick.add(pid)
                    state.save(state_path)
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "recovered",
                            "project_id": pid,
                            "orch_id": orch.id,
                            "kind": kind_label,
                            "fact_key": notice_key,
                            "client_message_id": cid,
                        }
                    )
                    continue

                detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
                record_event(
                    {
                        "ts": captured_str,
                        "event": "recover_error",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "kind": kind_label,
                        "fact_key": notice_key,
                        "client_message_id": cid,
                        "returncode": res.returncode,
                        "detail": detail.splitlines()[0],
                    }
                )
                failures = (
                    max(
                        int(state.sent_keys.get(key, {}).get("recover_failures", 0))
                        for key in keys
                    )
                    + 1
                )
                for key in keys:
                    entry = state.sent_keys.get(key)
                    if entry is not None:
                        entry["recover_failures"] = failures
                if _is_cid_not_found(res) or failures >= 2:
                    for key in keys:
                        state.sent_keys.pop(key, None)
                    state.save(state_path)
                else:
                    state.save(state_path)
                    deferred_ci_prs.update(notice_ci_prs)
                    continue

            if (
                pid not in streak_incremented_this_tick
                and kind_label != "Q_quota_back"
                and state.unanswered_streak.get(pid, 0) >= config.max_unanswered_alerts
            ):
                reason = "orch_unresponsive_2_alerts"
                friendly_machine = _friendly_machine_name(curr_foto.machine)
                streak_count = state.unanswered_streak.get(pid, 0)
                esc_text = (
                    f"Timbre en {friendly_machine}, proyecto {pid}.\n"
                    f"El coordinador no respondió después de {streak_count} avisos seguidos. "
                    f"Pausé las alertas de este proyecto. "
                    f"Revisa Agent Orchestrator en {friendly_machine} y reactívalo con timbre silence rm {pid}."
                )
                if config.dry_run:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "dry_run_escalated_unresponsive",
                            "project_id": pid,
                            "orch_id": orch.id,
                            "kind": kind_label,
                            "fact_key": notice_key,
                            "reason": reason,
                        }
                    )
                    continue

                esc_key = f"escalate_unresponsive:{pid}:{captured_str}"
                notify_res = _send_or_queue_david(
                    state=state,
                    state_path=state_path,
                    notifier=active_notifier,
                    fact_key=esc_key,
                    text=esc_text,
                    now_dt=captured_at,
                    kind="escalated_unresponsive",
                    project_id=pid,
                )
                silence.add(pid, reason, captured_at)
                silence.save(silence_path)
                record_event(
                    {
                        "ts": captured_str,
                        "event": "escalated_unresponsive",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "kind": kind_label,
                        "fact_key": notice_key,
                        "reason": reason,
                        "notified": notify_res.ok,
                    }
                )
                continue

            cid = fact_client_message_id(notice_key)
            msg = format_notice_message(notice)
            argv = guard.build_ao_send_argv(
                resolved_ao,
                orch.id,
                msg,
                client_message_id=cid,
            )
            if config.dry_run:
                record_event(
                    {
                        "ts": captured_str,
                        "event": "dry_run_ao_send",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "kind": kind_label,
                        "fact_key": notice_key,
                        "client_message_id": cid,
                        "argv": argv,
                    }
                )
                continue

            # Write-ahead pending_send before invoking `ao send`
            spell = _idle_spell_for(notice, sessions_by_id)
            baseline = _f1_baseline_for(notice, sessions_by_id, orch)
            for key in keys:
                state.sent_keys[key] = {
                    "status": "pending_send",
                    "updated_at": captured_str,
                    "client_message_id": cid,
                    "orch_id": orch.id,
                    "covered": list(keys),
                    "covered_idle": spell,
                }
                if key in baseline:
                    state.sent_keys[key]["f1_baseline"] = baseline[key]
            state.save(state_path)

            res = run_guarded(runner, argv, AO_SEND_TIMEOUT_SECONDS, scope="send")
            if res.returncode == 0:
                for key in keys:
                    state.sent_keys[key] = {
                        "status": "sent",
                        "updated_at": captured_str,
                        "client_message_id": cid,
                        "orch_id": orch.id,
                    }
                    if key in baseline:
                        state.sent_keys[key]["f1_baseline"] = baseline[key]
                state.covered_idle.update(spell)
                state.hourly_sends.setdefault(pid, []).append(captured_str)
                state.last_alert_check[pid] = {
                    "orch_last_at": format_utc_timestamp(orch.last_activity_at),
                    "fact_key": notice_key,
                    "sent_at": captured_str,
                    "orch_id": orch.id,
                }
                if pid not in streak_incremented_this_tick and kind_label != "Q_quota_back":
                    state.unanswered_streak[pid] = state.unanswered_streak.get(pid, 0) + 1
                    streak_incremented_this_tick.add(pid)
                state.save(state_path)
                record_event(
                    {
                        "ts": captured_str,
                        "event": "sent",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "kind": kind_label,
                        "fact_key": notice_key,
                        "client_message_id": cid,
                    }
                )
            else:
                detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
                record_event(
                    {
                        "ts": captured_str,
                        "event": "send_error",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "kind": kind_label,
                        "fact_key": notice_key,
                        "client_message_id": cid,
                        "returncode": res.returncode,
                        "detail": detail.splitlines()[0],
                    }
                )
                deferred_ci_prs.update(notice_ci_prs)
        if not config.dry_run:
            _finalize_quota_backs(
                state,
                record_event,
                captured_str,
                only_projects=config.only_projects,
            )
            merged_foto = _merge_last_foto(
                prev_foto,
                curr_foto,
                only_projects=config.only_projects,
                deferred_ci_prs=deferred_ci_prs,
                failed_gh_repos=_extract_failed_gh_repos(curr_foto),
                paused_project_ids=frozenset(blocked_pids),
                unannounced_worker_ids=_unannounced_workers(prev_foto, curr_foto, state),
            )
            save_last_foto(last_foto_path, merged_foto)
            state.save(state_path)

        return TickReport(
            status="ok",
            actions=tuple(actions),
            hechos_count=len(hechos),
            machine=curr_foto.machine,
            ao_version=curr_foto.ao_version,
            code_commit=commit,
        )


def _safe_ts_after(raw: str, cutoff: datetime) -> bool:
    try:
        return parse_utc_timestamp(raw) > cutoff
    except ValueError:
        return False
