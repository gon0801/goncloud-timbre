"""One tick: lock, load, read, decide, deliver, advance the baseline.

`run_tick` is the only entry point and it is short on purpose (plan §3.2, §7 PR8):
every step it names is one method of `TickEnv`, and the judgement lives in
`decide` while the actions live in `delivery`.

`TickConfig.dry_run` is read here and nowhere else: `TickEnv.build` picks one mode
object, and that object owns the lock, the destination of the events, the
corruption marker, the repository cache and what `finish` saves. `run` keeps the
ledger, the Foto and the outlet as its own locals, so no phase hands state to the
next one through the environment.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
from typing import Any, Literal

from timbre.ao import AO_READ_TIMEOUT_SECONDS, AoClient
from timbre import keys as timbre_keys
from timbre.decide import (
    DavidAlert,
    Plan,
    ProviderLookup,
    Remigrated,
    View,
    decide,
    remigrated_alert,
)
from timbre.delivery import deliver_remigrated, execute
from timbre.guard import ActionGuard, CommandRunner, Notifier, make_ssh_telegram_notifier
from timbre.outlets import DryOutlet, NotifyOutcome, Outlet, RealOutlet
from timbre.lector import missing_ao_binary, read_foto, resolve_ao_binary
from timbre.ledger import AlertPhase, Ledger, QueuedAlert, RetryContext
from timbre.models import (
    CliContractError,
    DaemonOffline,
    DetectorConfig,
    Foto,
    FotoOk,
    ReadOutcome,
    SessionSnapshot,
    format_utc_timestamp,
)
from timbre.quota import after_probes
from timbre.texts import stopped_contract_text, state_corruption_text
from timbre.source import code_commit
from timbre.store import (
    SilenceStore,
    StateCorruptionError,
    StateDir,
    Telemetry,
    append_jsonl,
    atomic_write_json,
    file_fingerprint,
)


@dataclass(frozen=True, slots=True)
class TickConfig:
    """Everything one tick may be told from outside; thresholds live in `DetectorConfig`."""

    detector: DetectorConfig = DetectorConfig()
    max_unanswered_alerts: int = 2
    # The projects this tick may act on; `None` is all of them. `decide.View.of` is the
    # only reader: it intersects this with the projects read whole.
    only_projects: frozenset[str] | None = None
    dry_run: bool = False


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


@dataclass(frozen=True, slots=True)
class UnsilenceResult:
    """What `silence rm` did: the transaction completed, found nothing, or met the tick."""

    status: Literal["removed", "not_found", "busy"]


@dataclass(frozen=True, slots=True)
class SilenceResult:
    """What `silence add` did: the silence is on disk, or the tick holds the lock."""

    status: Literal["added", "busy"]
    entry: dict[str, str] = field(default_factory=dict)


# -- the two modes --------------------------------------------------------------------


class _RealMode:
    """The real tick's share: it takes the lock and writes what the tick decides."""

    def __init__(
        self,
        *,
        state: StateDir,
        actions: list[dict[str, Any]],
        notifier: Notifier,
        client: AoClient,
    ) -> None:
        self.state = state
        self.actions = actions
        self.notifier = notifier
        self.client = client

    def lock(self) -> AbstractContextManager[bool]:
        return self.state.lock()

    def record(self, event: dict[str, Any]) -> None:
        """Keep the event for the report and append it to the log."""
        self.actions.append(event)
        append_jsonl(self.state.events, event)

    def mark_clean(self) -> None:
        """A tick that read the state whole takes the corruption marker with it."""
        if not self.state.marker.exists():
            return
        try:
            self.state.marker.unlink()
        except OSError:
            pass

    def notify_corruption(
        self, exc: StateCorruptionError, text: str, at: datetime
    ) -> tuple[bool, bool]:
        """One Telegram per file fingerprint, and the marker that remembers it."""
        fingerprint = file_fingerprint(exc.path, stat_fallback=True)
        if _read_marker(self.state.marker) == fingerprint:
            return False, True
        notified = self.notifier(text).ok
        if notified:
            atomic_write_json(
                self.state.marker,
                {
                    "fingerprint": fingerprint,
                    "path": str(exc.path),
                    "notified_at": format_utc_timestamp(at),
                },
            )
        return notified, False

    @property
    def repo_cache_path(self) -> Path | None:
        return self.state.repo_cache

    def outlet(
        self,
        *,
        guard: ActionGuard,
        ledger: Ledger,
        silence: SilenceStore,
        tel: Telemetry,
    ) -> Outlet:
        return RealOutlet(
            client=self.client,
            guard=guard,
            ao_bin=self.client.ao_bin,
            tel=tel,
            ledger=ledger,
            state_path=self.state.state,
            notifier=self.notifier,
            silence=silence,
            silence_path=self.state.silence,
        )

    def contract_alert(
        self,
        alert: DavidAlert,
        ledger: Ledger,
        outlet: Outlet,
        at: datetime,
    ) -> NotifyOutcome | None:
        """The once-per-template warning: not said twice, saved before it goes out."""
        if ledger.already_said(alert.fact_key):
            return None
        ledger.prune(at)
        return outlet.notify_once(alert, at)

    def close(
        self,
        plan: Plan,
        ledger: Ledger,
        foto: Foto,
        outlet: Outlet,
        tel: Telemetry,
        config: TickConfig,
    ) -> None:
        """Close the provider machine and advance the baseline."""
        at = foto.captured_at
        ledger.quota, probe_events = after_probes(
            ledger.quota,
            delivered=ledger.marks.delivered,
            projects=plan.quota_scope,
            now=at,
        )
        tel.emit_all(event.to_dict(at) for event in probe_events)
        ledger.baseline, baseline_events = plan.baseline.advance(
            foto,
            processed=plan.view.processed,
            pr_frozen=plan.view.pr_frozen | frozenset(plan.quota.blocked),
            kept_ci=plan.kept_ci(ledger.marks.delivered),
            delivered=ledger.marks.delivered,
            cut_fresh_seconds=config.detector.cut_turn_fresh_seconds,
            now=at,
        )
        tel.emit_all(baseline_events)
        outlet.checkpoint()


class _DryMode:
    """The rehearsal's share: it announces what the tick would do and writes nothing."""

    def __init__(
        self,
        *,
        actions: list[dict[str, Any]],
        ao_bin: str,
    ) -> None:
        self.ao_bin = ao_bin
        self.actions = actions

    def lock(self) -> AbstractContextManager[bool]:
        return nullcontext(True)

    def record(self, event: dict[str, Any]) -> None:
        self.actions.append(event)

    def mark_clean(self) -> None:
        return None

    def notify_corruption(
        self, exc: StateCorruptionError, text: str, at: datetime
    ) -> tuple[bool, bool]:
        return False, False

    @property
    def repo_cache_path(self) -> Path | None:
        return None

    def outlet(
        self,
        *,
        guard: ActionGuard,
        ledger: Ledger,
        silence: SilenceStore,
        tel: Telemetry,
    ) -> Outlet:
        return DryOutlet(
            guard=guard,
            ao_bin=self.ao_bin,
            tel=tel,
            silence=silence,
            ledger=ledger,
        )

    def contract_alert(
        self,
        alert: DavidAlert,
        ledger: Ledger,
        outlet: Outlet,
        at: datetime,
    ) -> NotifyOutcome | None:
        """A rehearsal announces it even while a copy waits in the queue, as it always did."""
        if ledger.marks.delivered(alert.fact_key):
            return None
        return outlet.notify_david(alert, at)

    def close(
        self,
        plan: Plan,
        ledger: Ledger,
        foto: Foto,
        outlet: Outlet,
        tel: Telemetry,
        config: TickConfig,
    ) -> None:
        return None


_Mode = _RealMode | _DryMode


@dataclass
class TickEnv:
    """Everything one tick needs, built once: paths, clock, telemetry and its mode."""

    state_dir: Path
    machine: str
    runner: CommandRunner | None
    # The `ao` this tick found, resolved at build; `None` when the machine has none.
    ao_bin: str | None
    gh_bin: str | None
    config: TickConfig
    now: Callable[[], datetime] | None
    commit: str | None
    now_dt: datetime
    ao: AoClient
    tel: Telemetry
    mode: _Mode
    silence: SilenceStore = field(default_factory=SilenceStore)
    # A result of `load`, not state handed to the next phase: `cli` names the file a
    # `state_error` found after the run reported it.
    error: StateCorruptionError | None = None

    # -- building ---------------------------------------------------------------------

    @classmethod
    def build(
        cls,
        state_dir: Path,
        *,
        machine: str | None,
        runner: CommandRunner | None,
        notifier: Notifier | None,
        ao_bin: str | None,
        gh_bin: str | None,
        config: TickConfig,
        now: Callable[[], datetime] | None,
    ) -> TickEnv:
        resolved = machine if machine is not None else socket.gethostname()
        now_dt = (now() if now is not None else datetime.now(timezone.utc)).astimezone(
            timezone.utc
        )
        resolved_ao = resolve_ao_binary() if ao_bin is None else ao_bin
        client = AoClient(
            runner,
            # `early()` and the outlet need a name even with no binary; the read names it.
            resolved_ao or "ao",
            AO_READ_TIMEOUT_SECONDS,
        )
        telegram = notifier if notifier is not None else make_ssh_telegram_notifier()
        actions: list[dict[str, Any]] = []
        mode: _Mode = (
            _DryMode(actions=actions, ao_bin=client.ao_bin)
            if config.dry_run
            else _RealMode(
                state=StateDir(state_dir),
                actions=actions,
                notifier=telegram,
                client=client,
            )
        )
        return cls(
            state_dir=state_dir,
            machine=resolved,
            runner=runner,
            ao_bin=resolved_ao,
            gh_bin=gh_bin,
            config=config,
            now=now,
            commit=code_commit(),
            now_dt=now_dt,
            ao=client,
            mode=mode,
            tel=Telemetry(lambda event: mode.record(event), now=lambda: now_dt),
        )

    # -- the parts of the tick --------------------------------------------------------

    def load(self) -> Ledger | None:
        """Load the ledger and the silences; a corrupt file stops the tick once per fingerprint."""
        paths = StateDir(self.state_dir)
        try:
            ledger = Ledger.load(paths.state)
            self.silence = SilenceStore.load(paths.silence)
        except StateCorruptionError as exc:
            self.error = exc
            self._state_error(exc)
            return None
        self.mode.mark_clean()
        return ledger

    def _state_error(self, exc: StateCorruptionError) -> None:
        text = state_corruption_text(self.machine, exc.path)
        notified, deduped = self.mode.notify_corruption(exc, text, self.now_dt)
        self.tel.emit(
            "state_corruption_error",
            ts=format_utc_timestamp(self.now_dt),
            machine=self.machine,
            path=str(exc.path),
            detail=exc.detail,
            notified=notified,
            deduped=deduped,
        )

    def early(self, ledger: Ledger, outlet: Outlet) -> None:
        """The alerts that do not depend on the photo, before AO is read.

        The queue only carries Telegrams, so the outlet this phase needs never sends:
        it is built with an empty guard, before any Foto exists. A v1 state found again
        after a migration sounds here too, because the first write of the tick would
        turn it into v2 and take the warning's evidence with it.
        """
        outlet.retry_alerts(
            AlertPhase.EARLY,
            RetryContext(
                view=View.of(None, self.config),
                silenced=outlet.silenced_projects(),
            ),
            self.tel,
        )
        alert = remigrated_alert(ledger, self.machine)
        if alert is not None:
            deliver_remigrated(alert, outlet, self.tel, self.now_dt)

    def read(self) -> ReadOutcome:
        """Read the current Foto with the tick's own client; a rehearsal writes no cache.

        A machine with no `ao` is answered here, not in `build`, so a stored Foto
        still previews (plan PR6).
        """
        stop = missing_ao_binary(self.ao_bin)
        if stop is not None:
            return stop
        return read_foto(
            self.ao,
            machine=self.machine,
            gh_bin=self.gh_bin,
            repo_cache_path=self.mode.repo_cache_path,
            now=self.now,
        )

    def run(
        self,
        *,
        read: Callable[[], ReadOutcome] | None = None,
        default_provider: ProviderLookup | None = None,
    ) -> TickReport:
        """Run the full tick sequence once; callers may inject a pre-loaded Foto and lookup.

        `run_tick` and `cli._emit_plan` share this sequence, so the tick and its
        `detect --state-dir` rehearsal cannot drift: lock, state, early phase, read,
        outlet, prune, decide, execute, close and report happen here and nowhere else.
        A stored Foto is passed as a `read` that returns it without touching AO, and
        its provider lookup is injected too.
        """
        with self.mode.lock() as held:
            if not held:
                return self.report("busy")
            ledger = self.load()
            if ledger is None:
                return self.report("state_error")
            outlet = self.outlet_for(ledger, ())
            self.early(ledger, outlet)
            outcome = self.read() if read is None else read()
            if not isinstance(outcome, FotoOk):
                return self.report_stop(outcome, ledger, outlet)
            foto = outcome.foto
            outlet = self.outlet_for(ledger, foto.sessions)
            ledger.prune(foto.captured_at)
            plan = decide(
                foto,
                ledger,
                self.silence,
                self.config,
                default_provider=(
                    self.ao.default_provider
                    if default_provider is None
                    else default_provider
                ),
            )
            execute(plan, ledger, outlet, self.tel)
            self.mode.close(plan, ledger, foto, outlet, self.tel, self.config)
            return self.report(
                "ok",
                ao_version=foto.ao_version,
                hechos_count=plan.hechos_count,
                machine=foto.machine,
            )

    def outlet_for(self, ledger: Ledger, sessions: Sequence[SessionSnapshot]) -> Outlet:
        """The tick's outlet for these sessions: the mode decides which one it builds."""
        return self.mode.outlet(
            guard=ActionGuard(sessions),
            ledger=ledger,
            silence=self.silence,
            tel=self.tel,
        )

    def report_stop(
        self, outcome: DaemonOffline | CliContractError, ledger: Ledger, outlet: Outlet
    ) -> TickReport:
        """A read that stopped the tick: silent when AO is down, one Telegram per template."""
        if isinstance(outcome, DaemonOffline):
            self.tel.emit(
                "daemon_offline",
                ts=format_utc_timestamp(self.now_dt),
                machine=self.machine,
                reason=outcome.reason,
            )
            return self.report("daemon_offline")
        self._contract_error(outcome, ledger, outlet)
        return self.report("cli_contract_error", ao_version=outcome.ao_version)

    def _contract_error(
        self, outcome: CliContractError, ledger: Ledger, outlet: Outlet
    ) -> None:
        """A global command broke its contract: one alert per machine, version and template."""
        drift_key = timbre_keys.drift(self.machine, outcome.ao_version, outcome.command)
        text = stopped_contract_text(
            machine=self.machine,
            ao_version=outcome.ao_version,
            project_id=outcome.project_id,
            session_id=outcome.session_id,
        )
        alert = DavidAlert(
            fact_key=drift_key, text=text, kind="cli_contract_error"
        )
        out = self.mode.contract_alert(alert, ledger, outlet, self.now_dt)
        self.tel.emit(
            "cli_contract_error",
            ts=format_utc_timestamp(self.now_dt),
            machine=self.machine,
            ao_version=outcome.ao_version,
            command=outcome.command,
            detail=outcome.detail,
            drift_key=drift_key,
            notified=bool(out is not None and out.ok),
        )

    def report(
        self,
        status: Literal["ok", "busy", "daemon_offline", "cli_contract_error", "state_error"],
        *,
        ao_version: str | None = None,
        hechos_count: int = 0,
        machine: str | None = None,
    ) -> TickReport:
        return TickReport(
            status=status,
            actions=tuple(self.mode.actions),
            hechos_count=hechos_count,
            machine=machine if machine is not None else self.machine,
            ao_version=ao_version,
            code_commit=self.commit,
        )


def _read_marker(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict) and isinstance(payload.get("fingerprint"), str):
        return payload["fingerprint"]
    return None


@dataclass(frozen=True, slots=True)
class SilenceResult:
    """What `silence add` did: the silence is on disk, or the tick holds the lock."""

    status: Literal["added", "busy"]
    entry: dict[str, str] = field(default_factory=dict)


def silence_project(
    state_dir: Path,
    project_id: str,
    reason: str,
    *,
    now: Callable[[], datetime] | None = None,
) -> SilenceResult:
    """Silence a project under the tick's lock, once `silence.json` holds the entry."""
    paths = StateDir(state_dir)
    with paths.lock() as held:
        if not held:
            return SilenceResult("busy")
        store = SilenceStore.load(paths.silence)
        store.add(project_id, reason, now() if now is not None else datetime.now(timezone.utc))
        store.save(paths.silence)
        return SilenceResult("added", store.entries[project_id])


def unsilence_project(
    state_dir: Path,
    project_id: str,
    *,
    machine: str | None = None,
    now: Callable[[], datetime] | None = None,
) -> UnsilenceResult:
    """Lift a silence and reset its streak, writing in fail-safe order.

    The state goes first: `state.json` keeps the reset streak (and the queued v1
    warning), and only then does `silence.json` lose the silence. A failure between
    the two writes leaves the project silenced with a clean streak, so the next tick
    does not re-activate its alerts on a stale count; retrying `silence rm`
    converges. The `remigrated_v1` event is emitted only after the state it
    describes is on disk, so a failed write leaves no phantom event.
    """
    paths = StateDir(state_dir)
    with paths.lock() as held:
        if not held:
            return UnsilenceResult("busy")
        store = SilenceStore.load(paths.silence)
        if not store.remove(project_id):
            return UnsilenceResult("not_found")
        state_path = paths.state
        queued_remigrated: Remigrated | None = None
        if state_path.is_file():
            ledger = Ledger.load(state_path)
            ledger.attention.reset(project_id)
            now_dt = (
                now() if now is not None else datetime.now(timezone.utc)
            ).astimezone(timezone.utc)
            # A version 1 file is rewritten as version 2 here, without a tick to
            # warn first: queue the same warning the tick would send, so the next
            # `early()` delivers it once.
            alert = remigrated_alert(
                ledger, machine if machine is not None else socket.gethostname()
            )
            if (
                alert is not None
                and not ledger.marks.delivered(alert.fact_key)
                and not ledger.alerts.queued(alert.fact_key)
            ):
                ledger.alerts.push(
                    QueuedAlert(
                        fact_key=alert.fact_key,
                        text=alert.text,
                        queued_at=now_dt,
                        kind="remigrated_v1",
                        project_id=None,
                    )
                )
                queued_remigrated = alert
            # First atomic write: the state lands before the silence is lifted.
            ledger.save(state_path)
            if queued_remigrated is not None:
                # Only after the state is on disk, so no event describes a write
                # that never happened.
                Telemetry(
                    lambda event: append_jsonl(paths.events, event),
                    now=lambda: now_dt,
                ).emit(
                    "remigrated_v1",
                    ts=format_utc_timestamp(now_dt),
                    machine=queued_remigrated.machine,
                    fingerprint=queued_remigrated.fingerprint,
                    fact_key=queued_remigrated.fact_key,
                    notified=False,
                    queued=True,
                    deduped=False,
                )
        # Second atomic write: only now does the silence go.
        store.save(paths.silence)
        return UnsilenceResult("removed")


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
    env = TickEnv.build(
        state_dir,
        machine=machine,
        runner=runner,
        notifier=notifier,
        ao_bin=ao_bin,
        gh_bin=gh_bin,
        config=config,
        now=now,
    )
    return env.run()


__all__ = ["TickConfig", "TickEnv", "TickReport", "run_tick"]
