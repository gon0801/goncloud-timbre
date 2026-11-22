"""Timbre dispatcher: ActionGuard lock, rate cap, wake verification, and Telegram channel."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import json
from pathlib import Path
import socket
import subprocess
from typing import Any, Literal

from timbre.detector import detect
from timbre.lector import (
    CommandRunner,
    read_foto,
    resolve_ao_binary,
    run_subprocess,
)
from timbre.models import (
    CliContractError,
    DaemonOffline,
    DetectorConfig,
    FotoOk,
    Hecho,
    SessionSnapshot,
    format_utc_timestamp,
    parse_utc_timestamp,
)
from timbre.state import (
    PidLock,
    SilenceStore,
    TimbreState,
    append_jsonl,
    load_last_foto,
    save_last_foto,
)

AO_SEND_TIMEOUT_SECONDS = 15.0

_REMOTE_TG_SCRIPT = """
import html
import json
import sys
import urllib.error
import urllib.request

ENV_PATH = "/home/claw/.config/avisos/telegram.env"

def load_env(path):
    values = {}
    with open(path, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            values[key] = val
    return values

def main():
    env = load_env(ENV_PATH)
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        sys.stderr.write("missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID\\n")
        return 2

    payload = json.loads(sys.stdin.read())
    text = str(payload.get("text", ""))
    body = json.dumps(
        {
            "chat_id": chat_id,
            "text": html.escape(text, quote=False),
            "parse_mode": "HTML",
        },
        ensure_ascii=False,
    ).encode("utf-8")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if data.get("ok") is True:
                sys.stdout.write("ok\\n")
                return 0
            desc = str(data.get("description", "telegram api returned ok=false")).replace(token, "[REDACTED]")
            sys.stderr.write(desc + "\\n")
            return 1
    except urllib.error.HTTPError as exc:
        msg = f"http {exc.code}".replace(token, "[REDACTED]")
        sys.stderr.write(msg + "\\n")
        return 1
    except Exception as exc:
        msg = str(exc).replace(token, "[REDACTED]")
        sys.stderr.write(msg + "\\n")
        return 1

raise SystemExit(main())
""".strip()


class LockViolationError(RuntimeError):
    """Raised when an attempted AO action violates Timbre's hard-coded safety lock."""


class ActionGuard:
    """Hard-coded capability lock restricting Timbre to `ao send` on live orchestrators."""

    ALLOWED_AO_SUBCOMMANDS: frozenset[str] = frozenset({"send"})
    MESSAGE_PREFIX: str = "[TIMBRE] "
    MAX_MESSAGE_LEN: int = 400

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


def _build_ssh_telegram_argv(ssh_host: str, timeout: float) -> list[str]:
    """Build a shell-safe SSH argv that decodes and runs _REMOTE_TG_SCRIPT on the remote host."""
    script_b64 = base64.b64encode(_REMOTE_TG_SCRIPT.encode("utf-8")).decode("ascii")
    remote_cmd = f"python3 -c \"import base64;exec(base64.b64decode('{script_b64}'))\""
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={int(timeout)}",
        ssh_host,
        remote_cmd,
    ]


def make_ssh_telegram_notifier(
    ssh_host: str = "goncloud",
    timeout: float = 10.0,
) -> Notifier:
    """Create a Notifier that delivers HTML-escaped Telegram alerts via SSH on goncloud."""

    def _notify(text: str) -> NotifyResult:
        cmd = _build_ssh_telegram_argv(ssh_host, timeout)
        try:
            completed = subprocess.run(
                cmd,
                shell=False,
                input=json.dumps({"text": text}, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout + 5.0,
            )
        except FileNotFoundError as exc:
            return NotifyResult(ok=False, detail=f"ssh not found: {exc}")
        except subprocess.TimeoutExpired:
            return NotifyResult(ok=False, detail=f"ssh telegram timed out after {timeout}s")
        except OSError as exc:
            return NotifyResult(ok=False, detail=f"ssh os error: {exc}")

        if completed.returncode == 0:
            return NotifyResult(ok=True, detail=completed.stdout.strip() or "ok")
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"
        return NotifyResult(ok=False, detail=detail.splitlines()[0])

    return _notify


def fact_client_message_id(fact_key: str) -> str:
    """Derive a deterministic 24-hex idempotency key for ao send."""
    return hashlib.sha256(fact_key.encode("utf-8")).hexdigest()[:24]


def format_timbre_message(hecho: Hecho) -> str:
    """Format an orchestrator nudge with [TIMBRE] prefix and <= 400 chars."""
    collapsed_summary = " ".join(hecho.summary.split())
    raw = f"{ActionGuard.MESSAGE_PREFIX}{hecho.kind} ({hecho.project_id}): {collapsed_summary}"
    if len(raw) <= ActionGuard.MAX_MESSAGE_LEN:
        return raw
    return raw[: ActionGuard.MAX_MESSAGE_LEN - 3] + "..."


@dataclass(frozen=True, slots=True)
class TickConfig:
    rate_cap_per_hour: int = 6
    max_unanswered_alerts: int = 2
    idle_seconds: int = 120
    only_projects: frozenset[str] | None = None
    dry_run: bool = False


@dataclass(frozen=True, slots=True)
class TickReport:
    status: Literal["ok", "busy", "daemon_offline", "cli_contract_error"]
    actions: tuple[dict[str, Any], ...]
    hechos_count: int
    machine: str
    ao_version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "machine": self.machine,
            "ao_version": self.ao_version,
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
    state_dir.mkdir(parents=True, exist_ok=True)

    lock_path = state_dir / "timbre.lock"
    state_path = state_dir / "state.json"
    silence_path = state_dir / "silence.json"
    last_foto_path = state_dir / "last_foto.json"
    repo_cache_path = state_dir / "repo_cache.json"
    events_path = state_dir / "events.jsonl"

    with PidLock(lock_path) as lock:
        if not lock.acquired:
            return TickReport(
                status="busy",
                actions=(),
                hechos_count=0,
                machine=resolved_machine,
                ao_version=None,
            )

        now_dt = (now() if now is not None else datetime.now(timezone.utc)).astimezone(
            timezone.utc
        )
        active_notifier = notifier if notifier is not None else make_ssh_telegram_notifier()
        state = TimbreState.load(state_path)
        silence = SilenceStore.load(silence_path)
        prev_foto = load_last_foto(last_foto_path)
        actions: list[dict[str, Any]] = []

        def record_event(event: dict[str, Any]) -> None:
            actions.append(event)
            if not config.dry_run:
                append_jsonl(events_path, event)

        # 1. Retry pending David alerts from prior failed notifications
        if not config.dry_run and state.pending_david_alerts:
            remaining: list[dict[str, Any]] = []
            changed = False
            for item in state.pending_david_alerts:
                fk = str(item.get("fact_key", ""))
                text = str(item.get("text", ""))
                if not fk or not text:
                    changed = True
                    continue
                res = active_notifier(text)
                if res.ok:
                    state.sent_keys[fk] = {
                        "status": "sent",
                        "updated_at": format_utc_timestamp(now_dt),
                        "target": "david",
                        "kind": item.get("kind", "retry"),
                    }
                    changed = True
                    record_event(
                        {
                            "ts": format_utc_timestamp(now_dt),
                            "event": "david_retry_sent",
                            "fact_key": fk,
                            "project_id": item.get("project_id"),
                        }
                    )
                else:
                    remaining.append(item)
                    record_event(
                        {
                            "ts": format_utc_timestamp(now_dt),
                            "event": "david_retry_failed",
                            "fact_key": fk,
                            "project_id": item.get("project_id"),
                            "detail": res.detail,
                        }
                    )
            if changed:
                state.pending_david_alerts = remaining
                state.save(state_path)

        # 2. Read current Foto
        outcome = read_foto(
            machine=resolved_machine,
            runner=runner,
            ao_bin=ao_bin,
            gh_bin=gh_bin,
            repo_cache_path=repo_cache_path,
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
            )

        if isinstance(outcome, CliContractError):
            drift_key = f"cli_drift:{resolved_machine}:{outcome.ao_version}:{outcome.command}"
            prior = state.sent_keys.get(drift_key)
            notified = False
            alert_text = (
                f"[TIMBRE] CLI contract error on {resolved_machine} "
                f"(ao {outcome.ao_version}): {outcome.command} -> {outcome.detail}"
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
            )

        assert isinstance(outcome, FotoOk)
        curr_foto = outcome.foto
        captured_at = curr_foto.captured_at
        captured_str = format_utc_timestamp(captured_at)
        state.cleanup(captured_at)

        # 3. Wake confirmation check for previously alerted orchestrators
        for pid, rec in list(state.last_alert_check.items()):
            orch = _find_live_orchestrator(
                curr_foto.sessions,
                pid,
                preferred_id=rec.get("orch_id") if isinstance(rec.get("orch_id"), str) else None,
            )
            if orch is None:
                continue
            try:
                prev_orch_at = parse_utc_timestamp(str(rec["orch_last_at"]))
                sent_at = parse_utc_timestamp(str(rec["sent_at"]))
            except (KeyError, ValueError):
                continue
            if orch.last_activity_at > prev_orch_at:
                wake_latency_s = int((orch.last_activity_at - sent_at).total_seconds())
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
                        "wake_latency_s": wake_latency_s,
                    }
                )

        # 4. Run pure detector and apply project filter
        hechos = detect(
            prev_foto,
            curr_foto,
            config=DetectorConfig(worker_idle_seconds=config.idle_seconds),
        )
        if config.only_projects is not None:
            hechos = tuple(h for h in hechos if h.project_id in config.only_projects)

        guard = ActionGuard(curr_foto.sessions)
        sessions_by_id = {s.id: s for s in curr_foto.sessions}
        resolved_ao = ao_bin if ao_bin is not None else (resolve_ao_binary() or "ao")

        # 5. Dispatch each fact through silence, dedupe, lock, streak, and rate cap
        for hecho in hechos:
            pid = hecho.project_id

            if silence.is_silenced(pid):
                record_event(
                    {
                        "ts": captured_str,
                        "event": "suppressed_silenced",
                        "project_id": pid,
                        "kind": hecho.kind,
                        "fact_key": hecho.fact_key,
                    }
                )
                continue

            prior = state.sent_keys.get(hecho.fact_key)
            if prior and prior.get("status") == "sent":
                continue

            if hecho.target == "david":
                alert_text = (
                    f"[TIMBRE] {hecho.kind} ({curr_foto.machine} / {pid}): {hecho.summary}"
                )
                if config.dry_run:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "dry_run_notify_david",
                            "project_id": pid,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                            "text": alert_text,
                        }
                    )
                    continue

                if _has_pending_alert(state, hecho.fact_key):
                    continue

                res = _send_or_queue_david(
                    state=state,
                    state_path=state_path,
                    notifier=active_notifier,
                    fact_key=hecho.fact_key,
                    text=alert_text,
                    now_dt=captured_at,
                    kind=hecho.kind,
                    project_id=pid,
                )
                if res.ok:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "notified_david",
                            "project_id": pid,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                        }
                    )
                else:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "notify_david_failed",
                            "project_id": pid,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                            "detail": res.detail,
                        }
                    )
                continue

            # Target is orchestrator
            orch = sessions_by_id.get(hecho.orchestrator_id or "")
            if orch is None:
                continue

            if prior and prior.get("status") == "pending_send":
                cid = str(prior.get("client_message_id") or fact_client_message_id(hecho.fact_key))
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
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                            "client_message_id": cid,
                            "argv": argv,
                        }
                    )
                    continue

                res = runner(argv, AO_SEND_TIMEOUT_SECONDS)
                if res.returncode == 0:
                    state.sent_keys[hecho.fact_key] = {
                        "status": "sent",
                        "updated_at": captured_str,
                        "client_message_id": cid,
                        "orch_id": orch.id,
                    }
                    state.hourly_sends.setdefault(pid, []).append(captured_str)
                    state.last_alert_check[pid] = {
                        "orch_last_at": format_utc_timestamp(orch.last_activity_at),
                        "fact_key": hecho.fact_key,
                        "sent_at": captured_str,
                        "orch_id": orch.id,
                    }
                    state.unanswered_streak[pid] = state.unanswered_streak.get(pid, 0) + 1
                    state.save(state_path)
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "recovered",
                            "project_id": pid,
                            "orch_id": orch.id,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                            "client_message_id": cid,
                        }
                    )
                else:
                    detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "recover_error",
                            "project_id": pid,
                            "orch_id": orch.id,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                            "client_message_id": cid,
                            "returncode": res.returncode,
                            "detail": detail.splitlines()[0],
                        }
                    )
                continue

            if orch.activity == "active":
                record_event(
                    {
                        "ts": captured_str,
                        "event": "deferred_active",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "kind": hecho.kind,
                        "fact_key": hecho.fact_key,
                    }
                )
                continue

            if state.unanswered_streak.get(pid, 0) >= config.max_unanswered_alerts:
                reason = "orch_unresponsive_2_alerts"
                esc_text = (
                    f"[TIMBRE] Escalation ({curr_foto.machine} / {pid}): "
                    f"orchestrator {orch.id} unanswered after {state.unanswered_streak.get(pid, 0)} alerts; "
                    f"project silenced ({reason}). Trigger: {hecho.summary}"
                )
                if config.dry_run:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "dry_run_escalated_unresponsive",
                            "project_id": pid,
                            "orch_id": orch.id,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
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
                        "kind": hecho.kind,
                        "fact_key": hecho.fact_key,
                        "reason": reason,
                        "notified": notify_res.ok,
                    }
                )
                continue

            cutoff = captured_at - timedelta(minutes=60)
            recent = [
                raw
                for raw in state.hourly_sends.get(pid, [])
                if _safe_ts_after(raw, cutoff)
            ]
            state.hourly_sends[pid] = recent
            if len(recent) >= config.rate_cap_per_hour:
                reason = "rate_cap_6_per_hour"
                esc_text = (
                    f"[TIMBRE] Escalation ({curr_foto.machine} / {pid}): "
                    f"rate cap reached ({len(recent)}/{config.rate_cap_per_hour} in 60m); "
                    f"project silenced ({reason}). Trigger: {hecho.summary}"
                )
                if config.dry_run:
                    record_event(
                        {
                            "ts": captured_str,
                            "event": "dry_run_escalated_cap",
                            "project_id": pid,
                            "orch_id": orch.id,
                            "kind": hecho.kind,
                            "fact_key": hecho.fact_key,
                            "reason": reason,
                        }
                    )
                    continue

                esc_key = f"escalate_cap:{pid}:{captured_str}"
                notify_res = _send_or_queue_david(
                    state=state,
                    state_path=state_path,
                    notifier=active_notifier,
                    fact_key=esc_key,
                    text=esc_text,
                    now_dt=captured_at,
                    kind="escalated_cap",
                    project_id=pid,
                )
                silence.add(pid, reason, captured_at)
                silence.save(silence_path)
                record_event(
                    {
                        "ts": captured_str,
                        "event": "escalated_cap",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "kind": hecho.kind,
                        "fact_key": hecho.fact_key,
                        "reason": reason,
                        "notified": notify_res.ok,
                    }
                )
                continue

            cid = fact_client_message_id(hecho.fact_key)
            msg = format_timbre_message(hecho)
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
                        "kind": hecho.kind,
                        "fact_key": hecho.fact_key,
                        "client_message_id": cid,
                        "argv": argv,
                    }
                )
                continue

            # Write-ahead pending_send before invoking `ao send`
            state.sent_keys[hecho.fact_key] = {
                "status": "pending_send",
                "updated_at": captured_str,
                "client_message_id": cid,
                "orch_id": orch.id,
            }
            state.save(state_path)

            res = runner(argv, AO_SEND_TIMEOUT_SECONDS)
            if res.returncode == 0:
                state.sent_keys[hecho.fact_key] = {
                    "status": "sent",
                    "updated_at": captured_str,
                    "client_message_id": cid,
                    "orch_id": orch.id,
                }
                state.hourly_sends.setdefault(pid, []).append(captured_str)
                state.last_alert_check[pid] = {
                    "orch_last_at": format_utc_timestamp(orch.last_activity_at),
                    "fact_key": hecho.fact_key,
                    "sent_at": captured_str,
                    "orch_id": orch.id,
                }
                state.unanswered_streak[pid] = state.unanswered_streak.get(pid, 0) + 1
                state.save(state_path)
                record_event(
                    {
                        "ts": captured_str,
                        "event": "sent",
                        "project_id": pid,
                        "orch_id": orch.id,
                        "kind": hecho.kind,
                        "fact_key": hecho.fact_key,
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
                        "kind": hecho.kind,
                        "fact_key": hecho.fact_key,
                        "client_message_id": cid,
                        "returncode": res.returncode,
                        "detail": detail.splitlines()[0],
                    }
                )

        if not config.dry_run:
            save_last_foto(last_foto_path, curr_foto)
            state.save(state_path)

        return TickReport(
            status="ok",
            actions=tuple(actions),
            hechos_count=len(hechos),
            machine=curr_foto.machine,
            ao_version=curr_foto.ao_version,
        )


def _safe_ts_after(raw: str, cutoff: datetime) -> bool:
    try:
        return parse_utc_timestamp(raw) > cutoff
    except ValueError:
        return False
