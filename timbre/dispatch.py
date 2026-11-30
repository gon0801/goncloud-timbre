"""Timbre dispatcher: ActionGuard lock, rate cap, wake verification, and Telegram channel."""

from __future__ import annotations

from collections.abc import Callable, Container, Mapping, Sequence
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import socket
from typing import Any, Literal

from timbre import keys as timbre_keys
from timbre.ao import AoClient
from timbre.decide import View, ci_edge as _ci_edge, ci_kept_by, retain
from timbre.detector import detect
from timbre.guard import (
    _REMOTE_TG_SCRIPT,
    CmdResult,
    CommandRunner,
    LockViolationError,
    build_ssh_telegram_argv as _build_ssh_telegram_argv,
    execute_guarded,
    run_guarded,
)
from timbre.ledger import (
    AlertPhase,
    F1Anchor,
    Ledger,
    QueuedAlert,
    RetryAction,
    RetryContext,
    WakeCheck,
    resolve_anchors,
)
from timbre.lector import (
    read_foto,
    resolve_ao_binary,
)
from timbre.models import (
    KINDS,
    MAX_NOTICE_LEN,
    NOTICE_PREFIX,
    CliContractError,
    DaemonOffline,
    Deferral,
    DetectorConfig,
    FactTarget,
    Foto,
    FotoOk,
    GapScope,
    Hecho,
    HoldReason,
    ReadGap,
    SessionSnapshot,
    find_live_orchestrator as _find_live_orchestrator,
    format_utc_timestamp,
    notice_head,
    parse_utc_timestamp,
)
from timbre.quota import (
    EntryNotice,
    ack_notice,
    after_probes,
    is_quota_error,
    step as quota_step,
)
from timbre.state import (
    PidLock,
    SilenceStore,
    StateCorruptionError,
    append_jsonl,
    atomic_write_json,
)
from timbre.source import code_commit
from timbre.store import Telemetry

AO_SEND_TIMEOUT_SECONDS = 15.0
AO_READ_TIMEOUT_SECONDS = 10.0


class ActionGuard:
    """Hard-coded capability lock restricting Timbre to `ao send` on live orchestrators."""

    ALLOWED_AO_SUBCOMMANDS: frozenset[str] = frozenset({"send"})
    MESSAGE_PREFIX: str = NOTICE_PREFIX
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


# Re-exported for whoever imports it from here; the key lives in `timbre.keys`.
fact_client_message_id = timbre_keys.client_message_id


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

    @property
    def counts_toward_streak(self) -> bool:
        """A delivered notice counts as unanswered unless all it carries is exempt."""
        return any(KINDS[hecho.kind].counts_toward_streak for hecho in self.facts)


def _alert_nonstandard_session(
    *,
    state: Ledger,
    state_path: Path,
    notifier: Notifier,
    session: SessionSnapshot,
    machine: str,
    now_dt: datetime,
    config: TickConfig,
    tel: Telemetry,
) -> None:
    key = timbre_keys.nonstandard(machine, session)
    if state.nonstandard_notified(key):
        return
    text = _format_nonstandard_alert(session, machine)
    kind = f"{session.activity}_activity"
    if config.dry_run:
        tel.emit(
            "dry_run_notify_david",
            ts=format_utc_timestamp(now_dt),
            fact_key=key,
            kind=kind,
            text=text,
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
        sticky=True,
    )
    tel.emit(
        "nonstandard_session_activity",
        ts=format_utc_timestamp(now_dt),
        project_id=session.project_id,
        session_id=session.id,
        activity=session.activity,
        activity_detail=session.activity_detail,
        notified=res.ok,
    )


def _coalesce_hechos(hechos: Sequence[Hecho]) -> tuple[Notice, ...]:
    """Send one notice per quiet occasion: a worker's F1 and its PRs' F2_ci_done share it."""
    grouped: dict[tuple[str, str, str | None, str], list[Hecho]] = {}
    batches: list[list[Hecho]] = []
    for hecho in hechos:
        key = (
            (hecho.project_id, hecho.target, hecho.orchestrator_id, hecho.session_id)
            if KINDS[hecho.kind].groups_with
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
    return f"{notice_head(notice.kind_label, notice.project_id)}{body}"


def format_notice_message(notice: Notice) -> str:
    """Format one coordinator nudge with the notice prefix, cut to the message cap."""
    raw = _notice_text(notice)
    if len(raw) <= ActionGuard.MAX_MESSAGE_LEN:
        return raw
    return raw[: ActionGuard.MAX_MESSAGE_LEN - 3] + "..."


@dataclass(frozen=True, slots=True)
class TickConfig:
    max_unanswered_alerts: int = 2
    idle_seconds: int = 120
    stall_seconds: int = 600
    cut_fresh_seconds: int = 900
    # The projects this tick may act on; `None` is all of them. `decide.View.of` is the
    # only reader: it intersects this with the projects read whole.
    only_projects: Container[str] | None = None
    dry_run: bool = False


# A project left unread this long, for any reason, sounds once per episode (plan §3.4).
UNREADABLE_ALERT_SECONDS = 600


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


def _has_pending_alert(state: Ledger, fact_key: str) -> bool:
    return state.alerts.queued(fact_key)


def _send_or_queue_david(
    *,
    state: Ledger,
    state_path: Path,
    notifier: Notifier,
    fact_key: str,
    text: str,
    now_dt: datetime,
    kind: str,
    project_id: str | None,
    sticky: bool = False,
) -> NotifyResult:
    res = notifier(text)
    if res.ok:
        state.record_david_alert(fact_key, kind=kind, at=now_dt, sticky=sticky)
    elif not _has_pending_alert(state, fact_key):
        state.alerts.push(
            QueuedAlert(
                fact_key=fact_key,
                text=text,
                queued_at=now_dt,
                kind=kind,
                project_id=project_id,
                sticky=sticky,
            )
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


def _deliver_entry_notice(
    *,
    notice: EntryNotice,
    captured_at: datetime,
    state: Ledger,
    state_path: Path,
    notifier: Notifier,
    config: TickConfig,
    tel: Telemetry,
    silence: SilenceStore,
) -> None:
    """Announce one project entering a provider wait, acknowledging it first.

    The acknowledgment goes into the book before the notice goes out, and the state
    is saved with that notice (`_send_or_queue_david`). A tick that dies between two
    notices therefore leaves only the delivered one acknowledged: the next tick sends
    the other exactly once, and never repeats this one.
    """
    state.quota = ack_notice(state.quota, notice.project_id)
    pid = notice.project_id
    captured_str = format_utc_timestamp(captured_at)
    if config.dry_run:
        tel.emit(
            "dry_run_quota_notify_david",
            ts=captured_str,
            project_id=pid,
            kind="quota_wait",
            text=notice.text,
        )
    elif silence.is_silenced(pid):
        tel.emit(
            "quota_notice_silenced",
            ts=captured_str,
            project_id=pid,
            kind="quota_wait",
        )
    else:
        res = _send_or_queue_david(
            state=state,
            state_path=state_path,
            notifier=notifier,
            fact_key=notice.fact_key,
            text=notice.text,
            now_dt=captured_at,
            kind="quota_wait",
            project_id=pid,
        )
        if res.ok:
            tel.emit(
                "notified_david",
                ts=captured_str,
                project_id=pid,
                kind="quota_wait",
            )
        else:
            tel.emit(
                "notify_david_failed",
                ts=captured_str,
                project_id=pid,
                kind="quota_wait",
                detail=res.detail,
            )


def _quota_project_scope(foto: Foto, state: Ledger, view: View) -> frozenset[str]:
    """The projects the quota machine may touch this tick.

    The filter is whatever `--only-project` (narrowed by the projects read whole)
    already says, applied only to the projects the machine can reach, so every wait
    outside it keeps its state exactly as it was.
    """
    candidates = (
        {project.id for project in foto.projects}
        | {session.project_id for session in foto.sessions}
        | set(state.quota.projects())
    )
    return frozenset(pid for pid in candidates if view.allows(pid))


def _retry_alerts(
    *,
    phase: AlertPhase,
    ctx: RetryContext,
    state: Ledger,
    state_path: Path,
    notifier: Notifier,
    now_dt: datetime,
    config: TickConfig,
    tel: Telemetry,
) -> None:
    """Try the queued alerts whose phase is `phase`, in queue order.

    Every alert stays in its place in the queue unless it is sent or discarded, so
    the order David sees never depends on which phase touched it.
    """
    if config.dry_run or not state.alerts:
        return
    batch = state.alerts.due(phase, ctx)
    remaining: list[QueuedAlert] = []
    changed = False
    for decision in batch.decisions:
        item = decision.alert
        if decision.action is not RetryAction.SEND:
            if decision.action is RetryAction.DROP:
                changed = True
                if decision.reason is not None:
                    tel.emit(
                        decision.reason,
                        ts=format_utc_timestamp(now_dt),
                        fact_key=item.fact_key,
                        project_id=item.project_id,
                        kind=item.kind,
                    )
            else:
                remaining.append(item)
            continue
        res = notifier(item.text)
        if res.ok:
            state.record_david_alert(
                item.fact_key, kind=item.kind or "retry", at=now_dt, sticky=item.sticky
            )
            changed = True
            tel.emit(
                "david_retry_sent",
                ts=format_utc_timestamp(now_dt),
                fact_key=item.fact_key,
                project_id=item.project_id,
            )
        else:
            remaining.append(item)
            tel.emit(
                "david_retry_failed",
                ts=format_utc_timestamp(now_dt),
                fact_key=item.fact_key,
                project_id=item.project_id,
                detail=res.detail,
            )
    if changed:
        state.alerts.replace(remaining)
        state.save(state_path)


def _spoken_for_keys(
    notice: Notice,
    sessions_by_id: Mapping[str, SessionSnapshot],
) -> tuple[str, ...]:
    """The F1 keys a cut in this notice speaks for, at send time."""
    spoken: list[str] = []
    for hecho in notice.facts:
        if hecho.kind != "F7_turn_cut" or not hecho.session_id:
            continue
        session = sessions_by_id.get(hecho.session_id)
        if session is not None:
            spoken.append(
                timbre_keys.f1(
                    hecho.project_id,
                    hecho.session_id,
                    format_utc_timestamp(session.last_activity_at),
                )
            )
    return tuple(spoken)


def _anchors_for(
    notice: Notice,
    sessions_by_id: Mapping[str, SessionSnapshot],
    orch: SessionSnapshot,
    at: datetime,
) -> dict[str, F1Anchor]:
    """The F1 anchor of each F9 in this notice: the idle spell it found and the coordinator."""
    anchors: dict[str, F1Anchor] = {}
    for hecho in notice.facts:
        if hecho.kind != "F9_worker_new" or not hecho.session_id:
            continue
        worker = sessions_by_id.get(hecho.session_id)
        if worker is not None and worker.activity == "idle":
            anchors[hecho.fact_key] = F1Anchor(
                project_id=hecho.project_id,
                idle_at=format_utc_timestamp(worker.last_activity_at),
                orch_last_at=format_utc_timestamp(orch.last_activity_at),
                orch_id=orch.id,
                sent_at=at,
            )
    return anchors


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
    state: Ledger,
    state_path: Path,
    notifier: Notifier,
    foto: Foto,
    config: TickConfig,
    tel: Telemetry,
) -> None:
    """Record every gap; a broken contract sounds once per machine, AO version and template.

    TRANSIENT, MISSING and REJECTED gaps never sound here: the next tick reads again,
    and a project that stays unread sounds through `_alert_unreadable_projects`.
    """
    ts = format_utc_timestamp(foto.captured_at)
    announced: set[str] = set()
    for gap in foto.gaps:
        fields: dict[str, Any] = {
            "scope": gap.scope.value,
            "project_ids": list(gap.project_ids),
            "session_id": gap.session_id,
            "command": gap.command,
            "fault": gap.fault,
            "detail": gap.detail,
        }
        if gap.fault == "contract":
            drift_key = timbre_keys.drift(foto.machine, foto.ao_version, gap.command)
            notified = False
            if not (
                drift_key in announced
                or state.marks.delivered(drift_key)
                or _has_pending_alert(state, drift_key)
            ):
                text = _gap_drift_text(gap, foto.machine, foto.ao_version)
                if config.dry_run:
                    tel.emit(
                        "dry_run_notify_david",
                        ts=ts,
                        fact_key=drift_key,
                        kind="cli_contract_error",
                        text=text,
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
            fields.update({"drift_key": drift_key, "notified": notified})
        tel.emit("read_gap", ts=ts, **fields)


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
    state: Ledger,
    state_path: Path,
    notifier: Notifier,
    foto: Foto,
    config: TickConfig,
    silence: SilenceStore,
    scope: View,
    tel: Telemetry,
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
        return scope.scoped(pid)

    if not config.dry_run:
        for pid in state.unreadable_projects():
            if pid not in unread and in_scope(pid):
                state.clear_unreadable(pid)

    first_gap: dict[str, ReadGap] = {}
    for gap in foto.gaps:
        if gap.scope is GapScope.PROJECT:
            for pid in gap.project_ids:
                first_gap.setdefault(pid, gap)

    for pid in sorted(unread):
        if not in_scope(pid):
            continue
        since_raw = state.unreadable_at(pid)
        try:
            since = parse_utc_timestamp(since_raw) if since_raw else None
        except ValueError:
            since = None
        if since is None:
            since = foto.captured_at
            if not config.dry_run:
                state.note_unreadable(pid, foto.captured_at)
        if (foto.captured_at - since).total_seconds() < UNREADABLE_ALERT_SECONDS:
            continue
        key = timbre_keys.unreadable(foto.machine, pid, since)
        if state.marks.delivered(key) or _has_pending_alert(state, key):
            continue
        if silence.is_silenced(pid):
            tel.emit(
                "suppressed_silenced",
                ts=ts,
                project_id=pid,
                kind="project_unreadable",
                fact_key=key,
            )
            continue
        text = _unreadable_text(pid, first_gap[pid], since, foto.machine)
        if config.dry_run:
            tel.emit(
                "dry_run_notify_david",
                ts=ts,
                project_id=pid,
                kind="project_unreadable",
                fact_key=key,
                text=text,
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
        fields: dict[str, Any] = {
            "project_id": pid,
            "kind": "project_unreadable",
            "fact_key": key,
        }
        if not res.ok:
            fields["detail"] = res.detail
        tel.emit("notified_david" if res.ok else "notify_david_failed", ts=ts, **fields)


def _alert_remigrated_v1(
    *,
    state: Ledger,
    state_path: Path,
    notifier: Notifier,
    machine: str,
    now_dt: datetime,
    config: TickConfig,
    tel: Telemetry,
) -> None:
    """Sound once per file fingerprint when a v1 state comes back after a migration.

    The tell is a `respaldos/last_foto.v1.*.json`: only a complete migration writes
    one. A cut between the v1 copy and the v2 write leaves no such file, so it never
    earns a false alert (plan §17 note 3). The alert goes through the persistent
    David queue, so a Telegram failure on the migration tick is retried next tick.
    """
    fingerprint = state.remigrated_fingerprint or ""
    friendly = _friendly_machine_name(machine)
    fact_key = timbre_keys.remigrated_v1(machine, fingerprint)
    text = (
        f"Timbre en {friendly}.\n"
        "El estado interno volvió a la versión 1 después de haberse migrado, así que "
        "Timbre lo migrará otra vez.\n"
        "Qué significa: algún clon o proceso viejo escribió en esa carpeta; no se "
        "repetirán los avisos que ya se entregaron.\n"
        "Si no lo hiciste tú, revisa qué versión de Timbre corre en esa máquina."
    )
    notified = False
    queued = False
    deduped = False
    if not config.dry_run:
        if state.marks.delivered(fact_key) or state.alerts.queued(fact_key):
            deduped = True
        else:
            res = _send_or_queue_david(
                state=state,
                state_path=state_path,
                notifier=notifier,
                fact_key=fact_key,
                text=text,
                now_dt=now_dt,
                kind="remigrated_v1",
                project_id=None,
            )
            notified = res.ok
            queued = not res.ok
    tel.emit(
        "remigrated_v1",
        ts=format_utc_timestamp(now_dt),
        machine=machine,
        fingerprint=fingerprint,
        fact_key=fact_key,
        notified=notified,
        queued=queued,
        deduped=deduped,
    )


def run_tick(
    *,
    state_dir: Path,
    machine: str | None = None,
    runner: CommandRunner | None = None,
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

        tel = Telemetry(record_event, now=lambda: now_dt)
        # The pre-read View knows only `--only-project`: the EARLY phase and the
        # unreadable projects work before any Foto exists.
        boundary = View.of(None, config)

        corrupt_marker_path = state_dir / ".state_corruption_notified.json"
        try:
            state = Ledger.load(state_path)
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
            tel.emit(
                "state_corruption_error",
                ts=format_utc_timestamp(now_dt),
                machine=resolved_machine,
                path=str(exc.path),
                detail=exc.detail,
                notified=notified,
                deduped=deduped,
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

        state.event_sink = record_event

        # 1. Retry David alerts that do not depend on the current quota state.
        _retry_alerts(
            phase=AlertPhase.EARLY,
            ctx=RetryContext(
                only=boundary.only,
                silenced=frozenset(silence.entries),
            ),
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            now_dt=now_dt,
            config=config,
            tel=tel,
        )

        # The remigration alert is queued after the phase-1 retry, so a Telegram
        # failure on this tick waits for the next one instead of being retried here.
        if state.remigrated_v1:
            _alert_remigrated_v1(
                state=state,
                state_path=state_path,
                notifier=active_notifier,
                machine=resolved_machine,
                now_dt=now_dt,
                config=config,
                tel=tel,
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
            tel.emit(
                "daemon_offline",
                ts=format_utc_timestamp(now_dt),
                machine=resolved_machine,
                reason=outcome.reason,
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
            if not state.marks.delivered(drift_key):
                if config.dry_run:
                    tel.emit(
                        "dry_run_notify_david",
                        ts=format_utc_timestamp(now_dt),
                        fact_key=drift_key,
                        kind="cli_contract_error",
                        text=alert_text,
                    )
                elif not _has_pending_alert(state, drift_key):
                    state.prune(now_dt)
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

            tel.emit(
                "cli_contract_error",
                ts=format_utc_timestamp(now_dt),
                machine=resolved_machine,
                ao_version=outcome.ao_version,
                command=outcome.command,
                detail=outcome.detail,
                drift_key=drift_key,
                notified=notified,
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
        state.prune(captured_at)

        _alert_read_gaps(
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            foto=curr_foto,
            config=config,
            tel=tel,
        )
        _alert_unreadable_projects(
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            foto=curr_foto,
            config=config,
            silence=silence,
            scope=boundary,
            tel=tel,
        )
        # From here on the tick acts only on the projects read whole, by the same path
        # `--only-project` takes (plan §3.4). This is the one read of the filter.
        view = View.of(curr_foto, config)

        if curr_foto.reports_error:
            # A read that fails leaves F8 blind. Say it instead of pretending the
            # coordinator has no report waiting.
            tel.emit(
                "reports_unreadable",
                ts=captured_str,
                detail=curr_foto.reports_error,
            )

        for session in curr_foto.sessions:
            if session.is_terminated or session.activity not in ("waiting_input", "unknown"):
                continue
            if not view.allows(session.project_id):
                continue
            if silence.is_silenced(session.project_id):
                tel.emit(
                    "suppressed_silenced",
                    ts=format_utc_timestamp(now_dt),
                    project_id=session.project_id,
                    session_id=session.id,
                    kind=f"{session.activity}_activity",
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
                tel=tel,
            )

        # Retry queued quota notices only after confirming the coordinator is live.
        _retry_alerts(
            phase=AlertPhase.AFTER_FOTO,
            ctx=RetryContext(
                only=view.only,
                unread=view.unread,
                silenced=frozenset(silence.entries),
                live_orchestrators=frozenset(
                    session.project_id
                    for session in curr_foto.sessions
                    if session.role == "orchestrator" and not session.is_terminated
                ),
            ),
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            now_dt=now_dt,
            config=config,
            tel=tel,
        )

        # 3. Resolve quota before any normal activity alert. The machine is pure; the
        # one AO read it needs (a project's default model) comes in through the client.
        resolved_ao = ao_bin if ao_bin is not None else (resolve_ao_binary() or "ao")
        quota_scope = _quota_project_scope(curr_foto, state, view)
        quota_res = quota_step(
            state.quota,
            curr_foto,
            projects=quota_scope,
            now=captured_at,
            machine=_friendly_machine_name(curr_foto.machine),
            default_provider=AoClient(
                runner, resolved_ao, AO_READ_TIMEOUT_SECONDS
            ).default_provider,
        )
        state.quota = quota_res.book
        for quota_event in quota_res.events:
            tel.emit_all((quota_event.to_dict(captured_str),))
            if quota_event.name == "quota_wait_enter":
                # A project entering a wait starts its escalation count over, exactly
                # where the old in-place machine used to reset it.
                state.attention.reset(quota_event.fields["project_id"])
        blocked_pids = set(quota_res.blocked)
        quota_back = list(quota_res.probes)
        for notice in quota_res.notices:
            _deliver_entry_notice(
                notice=notice,
                captured_at=captured_at,
                state=state,
                state_path=state_path,
                notifier=active_notifier,
                config=config,
                tel=tel,
                silence=silence,
            )
        if config.dry_run:
            for pid in quota_res.book.projects():
                if pid not in blocked_pids:
                    continue
                held = quota_res.book.get(pid)
                if held is None:
                    continue
                tel.emit(
                    "dry_run_quota_hold",
                    ts=captured_str,
                    project_id=pid,
                    resume_at=(
                        format_utc_timestamp(held.resume_at)
                        if held.resume_at is not None else None
                    ),
                    next_check=format_utc_timestamp(held.next_check),
                )

        _retry_alerts(
            phase=AlertPhase.AFTER_QUOTA,
            ctx=RetryContext(
                only=view.only,
                unread=view.unread,
                silenced=frozenset(silence.entries),
                blocked=frozenset(blocked_pids),
            ),
            state=state,
            state_path=state_path,
            notifier=active_notifier,
            now_dt=now_dt,
            config=config,
            tel=tel,
        )

        # 4. Wake confirmation: only a turn that started after the notice and completed
        for pid, rec in state.attention.checks():
            if not view.allows(pid):
                continue
            if pid in blocked_pids:
                # A quota probe is answered by a healthy turn, which also closes the
                # incident. Keep the check: discarding it here would lose the wake.
                continue
            orch = _find_live_orchestrator(
                curr_foto.sessions,
                pid,
                preferred_id=rec.orch_id,
            )
            if orch is None or rec.sent_at is None:
                continue
            sent_at = rec.sent_at
            turn = orch.last_turn
            if turn is None or turn.started_at < sent_at:
                continue
            if turn.state == "completed":
                finished_at = turn.completed_at or orch.last_activity_at
                wake_latency_s = int((finished_at - sent_at).total_seconds())
                if not config.dry_run:
                    state.attention.confirmed(pid)
                tel.emit(
                    "wake_confirmed",
                    ts=captured_str,
                    project_id=pid,
                    orch_id=orch.id,
                    fact_key=rec.fact_key,
                    turn_id=turn.id,
                    wake_latency_s=wake_latency_s,
                )
            elif turn.state == "failed":
                if not config.dry_run:
                    state.attention.forget(pid)
                tel.emit(
                    "wake_failed_quota" if is_quota_error(turn.error) else "wake_failed",
                    ts=captured_str,
                    project_id=pid,
                    orch_id=orch.id,
                    fact_key=rec.fact_key,
                    turn_id=turn.id,
                    detail=(turn.error or "")[:200],
                )

        # 5. Run pure detector on the real Foto and the edge baseline
        f1_baselines, surviving_anchors = resolve_anchors(
            state.f1_anchors, curr_foto, state.marks
        )
        state.f1_anchors = surviving_anchors
        detection = detect(
            curr_foto,
            baseline=state.baseline,
            projects=view.processed,
            f1_anchors=f1_baselines,
            config=DetectorConfig(
                worker_idle_seconds=config.idle_seconds,
                worker_stall_seconds=config.stall_seconds,
                cut_turn_fresh_seconds=config.cut_fresh_seconds,
            ),
        )
        state.baseline, cut_events = state.baseline.remember_cuts(detection.hechos)
        tel.emit_all(cut_events)

        # 5. Hold what this tick may not act on, each with the reason it waited, then
        # send one notice per quiet occasion.
        nonstandard_pids = {
            session.project_id
            for session in curr_foto.sessions
            if session.role == "orchestrator"
            and not session.is_terminated
            and session.activity in ("waiting_input", "unknown")
            and view.allows(session.project_id)
        }
        retention = retain(
            detection.hechos,
            blocked=frozenset(blocked_pids),
            nonstandard=frozenset(nonstandard_pids),
            silenced=silence.is_silenced,
            delivered=state.marks.delivered,
            held_ci=detection.held_ci,
            quota_back=quota_back,
        )
        for item in retention.held:
            tel.emit(
                item.reason.value,
                ts=captured_str,
                project_id=item.hecho.project_id,
                kind=item.hecho.kind,
                fact_key=item.hecho.fact_key,
            )
        hechos = retention.kept
        covered_f8 = retention.covered_f8
        deferred_ci_prs: set[tuple[str, int]] = set(retention.ci_kept)

        guard = ActionGuard(curr_foto.sessions)
        sessions_by_id = {s.id: s for s in curr_foto.sessions}
        streak_incremented_this_tick: set[str] = set()
        for held_pid, held_pr in sorted(deferred_ci_prs):
            tel.emit(
                "held_ci_done",
                ts=captured_str,
                project_id=held_pid,
                pr=held_pr,
            )

        # The facts that survived every filter are the ones a notice may carry. Their
        # pending send, if any, decides whether the notice is a recovery.
        pending_hechos: list[Hecho] = list(hechos)
        recovery_cids: dict[str, str] = {}
        for hecho in pending_hechos:
            prior = state.marks.get(hecho.fact_key)
            if prior is not None and prior.status == "pending_send":
                recovery_cids[hecho.fact_key] = (
                    prior.client_message_id or fact_client_message_id(hecho.fact_key)
                )

        for notice, recovery_cid in _plan_notices(pending_hechos, recovery_cids):
            pid = notice.project_id
            kind_label = notice.kind_label
            notice_key = notice.fact_key
            notice_ci_prs = tuple(
                pr
                for pr in (_ci_edge(hecho) for hecho in notice.facts)
                if pr is not None
            )
            if silence.is_silenced(pid):
                # Silenced earlier in this same tick by an escalation: one escalation per
                # project, and its remaining notices wait like any silenced fact (B4).
                deferred_ci_prs.update(ci_kept_by(HoldReason.SILENCED, notice_ci_prs))
                tel.emit(
                    HoldReason.SILENCED.value,
                    ts=captured_str,
                    project_id=pid,
                    kind=kind_label,
                    fact_key=notice_key,
                )
                continue

            if notice.target == "david":
                alert_text = _format_david_hecho_message(notice.lead, curr_foto.machine)
                if config.dry_run:
                    tel.emit(
                        "dry_run_notify_david",
                        ts=captured_str,
                        project_id=pid,
                        kind=kind_label,
                        fact_key=notice_key,
                        text=alert_text,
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
                    tel.emit(
                        "notified_david",
                        ts=captured_str,
                        project_id=pid,
                        kind=kind_label,
                        fact_key=notice_key,
                    )
                else:
                    tel.emit(
                        "notify_david_failed",
                        ts=captured_str,
                        project_id=pid,
                        kind=kind_label,
                        fact_key=notice_key,
                        detail=res.detail,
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
                fields: dict[str, Any] = {
                    "project_id": pid,
                    "orch_id": orch.id,
                    "kind": kind_label,
                    "fact_key": notice_key,
                }
                if event_name == "deferred_not_idle":
                    fields["activity"] = orch.activity
                tel.emit(event_name, ts=captured_str, **fields)
                deferred_ci_prs.update(ci_kept_by(Deferral.ORCH_BUSY, notice_ci_prs))
                continue

            keys = tuple(hecho.fact_key for hecho in notice.facts)
            keys += tuple(
                key
                for hecho in notice.facts
                if KINDS[hecho.kind].covers_reports
                for key in covered_f8.get(hecho.session_id or "", ())
            )
            if recovery_cid is not None:
                cid = recovery_cid
                covered = state.marks.covered(keys[0], keys)
                argv = guard.build_ao_send_argv(
                    resolved_ao,
                    orch.id,
                    "",
                    client_message_id=cid,
                    recover_only=True,
                )
                if config.dry_run:
                    tel.emit(
                        "dry_run_recover_only",
                        ts=captured_str,
                        project_id=pid,
                        orch_id=orch.id,
                        kind=kind_label,
                        fact_key=notice_key,
                        client_message_id=cid,
                        argv=argv,
                    )
                    continue

                res = run_guarded(runner, argv, AO_SEND_TIMEOUT_SECONDS, scope="send")
                if res.returncode == 0:
                    state.marks.confirm(
                        covered, cid=cid, orch_id=orch.id, at=captured_at
                    )
                    state.absorb_anchors(covered, at=captured_at)
                    counts = (
                        notice.counts_toward_streak
                        and pid not in streak_incremented_this_tick
                    )
                    state.attention.note_sent(
                        pid,
                        WakeCheck(orch_id=orch.id, fact_key=notice_key, sent_at=captured_at),
                        counts=counts,
                    )
                    if counts:
                        streak_incremented_this_tick.add(pid)
                    state.save(state_path)
                    tel.emit(
                        "recovered",
                        ts=captured_str,
                        project_id=pid,
                        orch_id=orch.id,
                        kind=kind_label,
                        fact_key=notice_key,
                        client_message_id=cid,
                    )
                    continue

                detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
                tel.emit(
                    "recover_error",
                    ts=captured_str,
                    project_id=pid,
                    orch_id=orch.id,
                    kind=kind_label,
                    fact_key=notice_key,
                    client_message_id=cid,
                    returncode=res.returncode,
                    detail=detail.splitlines()[0],
                )
                failures = state.marks.bump_recover_failures(keys)
                if _is_cid_not_found(res) or failures >= 2:
                    state.marks.forget(keys)
                    state.save(state_path)
                else:
                    state.save(state_path)
                    deferred_ci_prs.update(
                        ci_kept_by(Deferral.RECOVER_TRANSIENT, notice_ci_prs)
                    )
                    continue

            if (
                pid not in streak_incremented_this_tick
                and notice.counts_toward_streak
                and state.attention.streak(pid) >= config.max_unanswered_alerts
            ):
                reason = "orch_unresponsive_2_alerts"
                friendly_machine = _friendly_machine_name(curr_foto.machine)
                streak_count = state.attention.streak(pid)
                esc_text = (
                    f"Timbre en {friendly_machine}, proyecto {pid}.\n"
                    f"El coordinador no respondió después de {streak_count} avisos seguidos. "
                    f"Pausé las alertas de este proyecto. "
                    f"Revisa Agent Orchestrator en {friendly_machine} y reactívalo con timbre silence rm {pid}."
                )
                if config.dry_run:
                    tel.emit(
                        "dry_run_escalated_unresponsive",
                        ts=captured_str,
                        project_id=pid,
                        orch_id=orch.id,
                        kind=kind_label,
                        fact_key=notice_key,
                        reason=reason,
                    )
                    continue

                esc_key = timbre_keys.escalation(pid, captured_at)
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
                tel.emit(
                    "escalated_unresponsive",
                    ts=captured_str,
                    project_id=pid,
                    orch_id=orch.id,
                    kind=kind_label,
                    fact_key=notice_key,
                    reason=reason,
                    notified=notify_res.ok,
                )
                deferred_ci_prs.update(ci_kept_by(Deferral.ESCALATED, notice_ci_prs))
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
                tel.emit(
                    "dry_run_ao_send",
                    ts=captured_str,
                    project_id=pid,
                    orch_id=orch.id,
                    kind=kind_label,
                    fact_key=notice_key,
                    client_message_id=cid,
                    argv=argv,
                )
                continue

            # Write-ahead pending_send before invoking `ao send`
            spoken_for = _spoken_for_keys(notice, sessions_by_id)
            anchors = _anchors_for(notice, sessions_by_id, orch, captured_at)
            state.marks.begin(
                keys,
                cid=cid,
                orch_id=orch.id,
                at=captured_at,
                covered=keys,
                spoken_for=spoken_for,
                anchors=anchors,
            )
            state.save(state_path)

            res = run_guarded(runner, argv, AO_SEND_TIMEOUT_SECONDS, scope="send")
            if res.returncode == 0:
                state.marks.confirm(keys, cid=cid, orch_id=orch.id, at=captured_at)
                state.absorb_anchors(keys, at=captured_at)
                counts = (
                    notice.counts_toward_streak
                    and pid not in streak_incremented_this_tick
                )
                state.attention.note_sent(
                    pid,
                    WakeCheck(orch_id=orch.id, fact_key=notice_key, sent_at=captured_at),
                    counts=counts,
                )
                if counts:
                    streak_incremented_this_tick.add(pid)
                state.save(state_path)
                tel.emit(
                    "sent",
                    ts=captured_str,
                    project_id=pid,
                    orch_id=orch.id,
                    kind=kind_label,
                    fact_key=notice_key,
                    client_message_id=cid,
                )
            else:
                detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
                tel.emit(
                    "send_error",
                    ts=captured_str,
                    project_id=pid,
                    orch_id=orch.id,
                    kind=kind_label,
                    fact_key=notice_key,
                    client_message_id=cid,
                    returncode=res.returncode,
                    detail=detail.splitlines()[0],
                )
                deferred_ci_prs.update(ci_kept_by(Deferral.SEND_ERROR, notice_ci_prs))
        if not config.dry_run:
            state.quota, probe_events = after_probes(
                state.quota,
                delivered=state.marks.delivered,
                projects=quota_scope,
                now=captured_at,
            )
            tel.emit_all(probe_event.to_dict(captured_str) for probe_event in probe_events)
            state.baseline, baseline_events = state.baseline.advance(
                curr_foto,
                processed=view.processed,
                pr_frozen=view.pr_frozen | frozenset(blocked_pids),
                kept_ci=frozenset(deferred_ci_prs),
                delivered=state.marks.delivered,
                cut_fresh_seconds=config.cut_fresh_seconds,
                now=captured_at,
            )
            tel.emit_all(baseline_events)
            state.save(state_path)

        return TickReport(
            status="ok",
            actions=tuple(actions),
            hechos_count=len(retention.counted),
            machine=curr_foto.machine,
            ao_version=curr_foto.ao_version,
            code_commit=commit,
        )
