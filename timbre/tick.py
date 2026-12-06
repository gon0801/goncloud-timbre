"""One tick: lock, load, read, decide, deliver, advance the baseline.

`run_tick` is the only entry point and it is short on purpose (plan §3.2, §7 PR8):
every step it names is one method of `TickEnv`, and the judgement lives in
`decide` while the actions live in `delivery`.

`TickConfig.dry_run` is read here and nowhere else: `TickEnv.outlet` picks a
`RealOutlet` or a `DryOutlet` once, and the null lock goes with the rehearsal.
Everything after that asks the outlet it was given, so no other module of the
package can take a second opinion on what a rehearsal is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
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
from timbre.delivery import (
    Outcome,
    deliver_remigrated,
    execute,
    retry_alerts,
    say_once,
)
from timbre.guard import ActionGuard, CommandRunner, Notifier, make_ssh_telegram_notifier
from timbre.outlets import DryOutlet, Meta, Outlet, RealOutlet
from timbre.lector import read_foto, resolve_ao_binary
from timbre.ledger import AlertPhase, Ledger, QueuedAlert, RetryContext
from timbre.models import (
    CliContractError,
    DaemonOffline,
    DetectorConfig,
    Foto,
    FotoOk,
    ReadOutcome,
    format_utc_timestamp,
)
from timbre.quota import after_probes
from timbre.texts import stopped_contract_text, state_corruption_text
from timbre.source import code_commit
from timbre.store import (
    OsLock,
    SilenceStore,
    StateCorruptionError,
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


@dataclass
class TickEnv:
    """Everything one tick needs, built once: paths, clock, telemetry and outlets."""

    state_dir: Path
    machine: str
    runner: CommandRunner | None
    notifier: Notifier
    ao_bin: str | None
    gh_bin: str | None
    config: TickConfig
    now: Callable[[], datetime] | None
    commit: str | None
    now_dt: datetime
    ao: AoClient
    tel: Telemetry
    silence: SilenceStore = field(default_factory=SilenceStore)
    ledger: Ledger | None = None
    outlet: Outlet | None = None
    foto: Foto | None = None
    error: StateCorruptionError | None = None
    actions: list[dict[str, Any]] = field(default_factory=list)
    captured_at: datetime | None = None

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
        env = cls(
            state_dir=state_dir,
            machine=resolved,
            runner=runner,
            notifier=notifier if notifier is not None else make_ssh_telegram_notifier(),
            ao_bin=ao_bin,
            gh_bin=gh_bin,
            config=config,
            now=now,
            commit=code_commit(),
            now_dt=now_dt,
            ao=AoClient(
                runner,
                ao_bin if ao_bin is not None else (resolve_ao_binary() or "ao"),
                AO_READ_TIMEOUT_SECONDS,
            ),
            tel=Telemetry(lambda event: env.record(event), now=lambda: env.now_dt),
        )
        return env

    @property
    def state_path(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def silence_path(self) -> Path:
        return self.state_dir / "silence.json"

    def record(self, event: dict[str, Any]) -> None:
        """Keep the event for the report and, in a real tick, append it to the log."""
        self.actions.append(event)
        if not self.config.dry_run:
            append_jsonl(self.state_dir / "events.jsonl", event)

    # -- the parts of the tick --------------------------------------------------------

    @contextmanager
    def lock(self) -> Iterator[bool]:
        """Hold the tick lock; a rehearsal takes none at all."""
        if self.config.dry_run:
            with nullcontext(True):
                yield True
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with OsLock(self.state_dir / "timbre.tick.lock") as held:
            yield held.acquired

    def load(self) -> Ledger | None:
        """Load the ledger and the silences; a corrupt file stops the tick once per fingerprint."""
        marker = self.state_dir / ".state_corruption_notified.json"
        try:
            self.ledger = Ledger.load(self.state_path)
            self.silence = SilenceStore.load(self.silence_path)
        except StateCorruptionError as exc:
            self.error = exc
            self._state_error(exc, marker)
            return None
        if not self.config.dry_run and marker.exists():
            try:
                marker.unlink()
            except OSError:
                pass
        return self.ledger

    def _state_error(self, exc: StateCorruptionError, marker: Path) -> None:
        text = state_corruption_text(self.machine, exc.path)
        fingerprint = file_fingerprint(exc.path, stat_fallback=True)
        notified = False
        deduped = False
        if not self.config.dry_run:
            if _read_marker(marker) == fingerprint:
                deduped = True
            else:
                notified = self.notifier(text).ok
                if notified:
                    atomic_write_json(
                        marker,
                        {
                            "fingerprint": fingerprint,
                            "path": str(exc.path),
                            "notified_at": format_utc_timestamp(self.now_dt),
                        },
                    )
        self.tel.emit(
            "state_corruption_error",
            ts=format_utc_timestamp(self.now_dt),
            machine=self.machine,
            path=str(exc.path),
            detail=exc.detail,
            notified=notified,
            deduped=deduped,
        )

    def early(self) -> None:
        """The alerts that do not depend on the photo, before AO is read.

        The queue only carries Telegrams, so the outlet this phase needs never sends:
        it is built with an empty guard, before any Foto exists. A v1 state found again
        after a migration sounds here too, because the first write of the tick would
        turn it into v2 and take the warning's evidence with it.
        """
        self.outlet_for()
        retry_alerts(
            self.ledger,
            self.outlet,
            self.tel,
            AlertPhase.EARLY,
            RetryContext(
                only=View.of(None, self.config).only,
                silenced=self.outlet.silenced_projects(),
            ),
        )
        alert = remigrated_alert(self.ledger, self.machine)
        if alert is not None:
            deliver_remigrated(alert, self.ledger, self.outlet, self.tel, self.now_dt)

    def read(self) -> ReadOutcome:
        """Read the current Foto; a rehearsal never writes the repo cache."""
        return read_foto(
            machine=self.machine,
            runner=self.runner,
            ao_bin=self.ao_bin,
            gh_bin=self.gh_bin,
            repo_cache_path=None if self.config.dry_run else self.state_dir / "repo_cache.json",
            now=self.now,
        )

    def outlet_for(self) -> Outlet:
        """The one branch of the tick: a rehearsal announces, a real tick acts."""
        guard = ActionGuard(self.foto.sessions if self.foto is not None else ())
        if self.config.dry_run:
            self.outlet = DryOutlet(
                guard=guard,
                ao_bin=self.ao.ao_bin,
                tel=self.tel,
                silence=self.silence,
            )
        else:
            self.outlet = RealOutlet(
                client=self.ao,
                guard=guard,
                ao_bin=self.ao.ao_bin,
                ledger=self.ledger,
                state_path=self.state_path,
                notifier=self.notifier,
                silence=self.silence,
                silence_path=self.silence_path,
            )
        return self.outlet

    def run(
        self,
        *,
        read: Callable[[], ReadOutcome] | None = None,
        default_provider: ProviderLookup | None = None,
    ) -> TickReport:
        """Run the full tick sequence once; callers may inject a pre-loaded Foto and lookup.

        `run_tick` and `cli._emit_plan` share this sequence, so the tick and its
        `detect --state-dir` rehearsal cannot drift: lock, state, early phase, read,
        outlet, prune, decide, execute, finish and report happen here and nowhere else.
        A stored Foto is passed as a `read` that returns it without touching AO, and
        its provider lookup is injected too.
        """
        with self.lock() as held:
            if not held:
                return self.report("busy")
            if self.load() is None:
                return self.report("state_error")
            self.early()
            outcome_read = self.read() if read is None else read()
            if not isinstance(outcome_read, FotoOk):
                return self.report_stop(outcome_read)
            self.captured_at = outcome_read.foto.captured_at
            self.foto = outcome_read.foto
            self.outlet_for()
            self.ledger.prune(outcome_read.foto.captured_at)
            plan = decide(
                outcome_read.foto,
                self.ledger,
                self.silence,
                self.config,
                default_provider=(
                    self.ao.default_provider
                    if default_provider is None
                    else default_provider
                ),
            )
            outcome = execute(plan, self.ledger, self.outlet, self.tel, self.config)
            self.finish(plan, outcome)
            return self.report(
                "ok",
                ao_version=outcome_read.foto.ao_version,
                hechos_count=plan.hechos_count,
                machine=outcome_read.foto.machine,
            )

    def report_stop(self, outcome: DaemonOffline | CliContractError) -> TickReport:
        """A read that stopped the tick: silent when AO is down, one Telegram per template."""
        if isinstance(outcome, DaemonOffline):
            self.tel.emit(
                "daemon_offline",
                ts=format_utc_timestamp(self.now_dt),
                machine=self.machine,
                reason=outcome.reason,
            )
            return self.report("daemon_offline")
        self._contract_error(outcome)
        return self.report("cli_contract_error", ao_version=outcome.ao_version)

    def _contract_error(self, outcome: CliContractError) -> None:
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
        notified = False
        if self.ledger.marks.delivered(drift_key):
            pass
        elif self.config.dry_run:
            # The base rehearsed this only while the key was undelivered; the queue is
            # never consulted in a rehearsal, exactly as before.
            if self.outlet is None:
                self.outlet_for()
            self.outlet.notify(
                text, Meta(action="notify", fact_key=drift_key, kind="cli_contract_error")
            )
        elif not self.ledger.alerts.queued(drift_key):
            self.ledger.prune(self.now_dt)
            out = say_once(self.ledger, self.outlet, alert, self.now_dt)
            notified = bool(out is not None and out.ok)
        self.tel.emit(
            "cli_contract_error",
            ts=format_utc_timestamp(self.now_dt),
            machine=self.machine,
            ao_version=outcome.ao_version,
            command=outcome.command,
            detail=outcome.detail,
            drift_key=drift_key,
            notified=notified,
        )

    def finish(self, plan: Plan, outcome: Outcome) -> None:
        """Close the provider machine and advance the baseline; a rehearsal writes nothing."""
        if self.config.dry_run:
            return
        ledger = self.ledger
        at = self.captured_at
        ledger.quota, probe_events = after_probes(
            ledger.quota,
            delivered=ledger.marks.delivered,
            projects=plan.quota_scope,
            now=at,
        )
        self.tel.emit_all(event.to_dict(at) for event in probe_events)
        ledger.baseline, baseline_events = plan.baseline.advance(
            self.foto,
            processed=plan.view.processed,
            pr_frozen=plan.view.pr_frozen | frozenset(plan.quota.blocked),
            kept_ci=outcome.kept_ci,
            delivered=ledger.marks.delivered,
            cut_fresh_seconds=self.config.detector.cut_turn_fresh_seconds,
            now=at,
        )
        self.tel.emit_all(baseline_events)
        self.outlet.checkpoint()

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
            actions=tuple(self.actions),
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
    with OsLock(state_dir / "timbre.tick.lock") as lock:
        if not lock.acquired:
            return UnsilenceResult("busy")
        silence_path = state_dir / "silence.json"
        store = SilenceStore.load(silence_path)
        if not store.remove(project_id):
            return UnsilenceResult("not_found")
        state_path = state_dir / "state.json"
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
                    lambda event: append_jsonl(state_dir / "events.jsonl", event),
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
        store.save(silence_path)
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
