"""Deliver a `Plan`: the only place that touches the world.

`decide` said what this tick does; this module does it in the order the tick has
always used (plan §3.3): the state that came back to v1, the gaps a broken contract
explained, a project unread for ten minutes, a session in an unknown activity, the
queued Telegrams of each phase, the provider machine, the wake notices, the facts a
filter held, and the notices themselves with `ao send`, `--recover-only`, the
Telegram to David and the escalation exactly as they used to go out.

`Outlet` is the only difference between a real tick and a rehearsal: `RealOutlet`
runs the action and saves the ledger; `DryOutlet` announces the same action with
`dry_run_*` and saves nothing. So `TickEnv` picks one, once, and no other module
looks at `dry_run`.

`checkpoint()` runs before and after every external action, which is what protects a
crashed tick and what stops a full disk from repeating a Telegram every tick (plan
§17 notes 16 and 24). Before each Telegram, `say_once` looks again at the mark and
the queue: a key already delivered or queued is never said twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from timbre import keys as timbre_keys
from timbre.ao import (
    AO_SEND_TIMEOUT_SECONDS,
    AoClient,
    cmd_detail as _first_line,
    is_cid_not_found as _is_cid_not_found,
)
from timbre.decide import (
    DavidAlert,
    Plan,
    PlannedNotice,
    Remigrated,
    _friendly_machine_name,
    ci_edge,
    fact_client_message_id,
    format_notice_message,
)
from timbre.guard import (
    ActionGuard,
    Notifier,
    NotifyResult,
    make_ssh_telegram_notifier,
)
from timbre.ledger import (
    AlertPhase,
    Ledger,
    QueuedAlert,
    RetryAction,
    RetryContext,
    WakeCheck,
)
from timbre.models import Deferral, HoldReason, SessionSnapshot, format_utc_timestamp
from timbre.quota import ack_notice
from timbre.store import SilenceStore
from timbre.store import Telemetry

if TYPE_CHECKING:  # the tick owns the config and imports this module
    from timbre.tick import TickConfig

# `NotifyResult`, `Notifier` and `make_ssh_telegram_notifier` come from `timbre.guard`,
# the only module allowed to run a process; this module re-exports them because it is
# the one that speaks to David.


# -- what an action reports back ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class Meta:
    """What a rehearsal announces about the action it replaces."""

    action: str
    fact_key: str
    kind: str
    project_id: str | None = None
    orch_id: str | None = None
    client_message_id: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class SendOutcome:
    """`DRY` when only announced, `OK` when `ao send` accepted it."""

    status: Literal["dry", "ok", "failed"]
    returncode: int | None = None
    detail: str = ""
    cid_not_found: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass(frozen=True, slots=True)
class NotifyOutcome:
    """`DRY` when only announced, `OK` when the Telegram went out."""

    status: Literal["dry", "ok", "failed"]
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


DRY_SEND = SendOutcome("dry")
DRY_NOTIFY = NotifyOutcome("dry")


# -- the two outlets ------------------------------------------------------------------


class Outlet(Protocol):
    """Everything an external action needs, and nothing about how it is decided."""

    rehearses: bool

    def send(
        self,
        session_id: str,
        message: str,
        *,
        client_message_id: str,
        recover_only: bool,
        meta: Meta,
    ) -> SendOutcome: ...

    def notify(self, text: str, meta: Meta) -> NotifyOutcome: ...

    def silenced(self, project_id: str) -> bool: ...

    def silenced_projects(self) -> frozenset[str]: ...

    def silence(self, project_id: str, reason: str, at: datetime) -> None: ...

    def checkpoint(self) -> None: ...

    def note(self, event: str, **fields: Any) -> None: ...


class _Channel:
    """What both outlets share: the guard, the AO binary and the silenced projects."""

    rehearses = False

    def __init__(self, *, guard: ActionGuard, ao_bin: str, silence: SilenceStore) -> None:
        self.guard = guard
        self.ao_bin = ao_bin
        self.silence_store = silence

    def silenced(self, project_id: str) -> bool:
        return self.silence_store.is_silenced(project_id)

    def silenced_projects(self) -> frozenset[str]:
        return frozenset(self.silence_store.entries)

    def silence(self, project_id: str, reason: str, at: datetime) -> None:
        return None

    def checkpoint(self) -> None:
        return None

    def note(self, event: str, **fields: Any) -> None:
        return None

    def send(
        self,
        session_id: str,
        message: str,
        *,
        client_message_id: str,
        recover_only: bool,
        meta: Meta,
    ) -> SendOutcome:
        argv = self.guard.build_ao_send_argv(
            self.ao_bin,
            session_id,
            message,
            client_message_id=client_message_id,
            recover_only=recover_only,
        )
        return self.deliver(argv, meta, client_message_id, recover_only)

    def deliver(
        self, argv: list[str], meta: Meta, client_message_id: str, recover_only: bool
    ) -> SendOutcome:
        raise NotImplementedError


class RealOutlet(_Channel):
    """Runs the action; the delivery writes the ledger before and after it."""

    def __init__(
        self,
        *,
        client: AoClient,
        guard: ActionGuard,
        ao_bin: str,
        ledger: Ledger,
        state_path: Path,
        notifier: Notifier,
        silence: SilenceStore,
        silence_path: Path,
    ) -> None:
        super().__init__(guard=guard, ao_bin=ao_bin, silence=silence)
        self.client = client
        self.ledger = ledger
        self.state_path = state_path
        self.notifier = notifier
        self.silence_path = silence_path

    def deliver(
        self, argv: list[str], meta: Meta, client_message_id: str, recover_only: bool
    ) -> SendOutcome:
        res = self.client.send(argv, timeout=AO_SEND_TIMEOUT_SECONDS)
        return SendOutcome(
            "ok" if res.returncode == 0 else "failed",
            res.returncode,
            _first_line(res),
            _is_cid_not_found(res),
        )

    def notify(self, text: str, meta: Meta) -> NotifyOutcome:
        res = self.notifier(text)
        return NotifyOutcome("ok" if res.ok else "failed", res.detail)

    def silence(self, project_id: str, reason: str, at: datetime) -> None:
        self.silence_store.add(project_id, reason, at)
        self.silence_store.save(self.silence_path)

    def checkpoint(self) -> None:
        self.ledger.save(self.state_path)


class DryOutlet(_Channel):
    """Announces the action with `dry_run_*` and writes nothing."""

    rehearses = True

    def __init__(self, *, guard: ActionGuard, ao_bin: str, tel: Telemetry, silence: SilenceStore) -> None:
        super().__init__(guard=guard, ao_bin=ao_bin, silence=silence)
        self.tel = tel

    def deliver(
        self, argv: list[str], meta: Meta, client_message_id: str, recover_only: bool
    ) -> SendOutcome:
        self.tel.emit(
            "dry_run_recover_only" if recover_only else "dry_run_ao_send",
            project_id=meta.project_id,
            orch_id=meta.orch_id,
            kind=meta.kind,
            fact_key=meta.fact_key,
            client_message_id=client_message_id,
            argv=argv,
        )
        return DRY_SEND

    def notify(self, text: str, meta: Meta) -> NotifyOutcome:
        if meta.action == "escalation":
            self.tel.emit(
                "dry_run_escalated_unresponsive",
                project_id=meta.project_id,
                orch_id=meta.orch_id,
                kind=meta.kind,
                fact_key=meta.fact_key,
                reason=meta.reason,
            )
        elif meta.action == "quota_notify":
            self.tel.emit(
                "dry_run_quota_notify_david",
                project_id=meta.project_id,
                kind=meta.kind,
                fact_key=meta.fact_key,
                text=text,
            )
        else:
            fields: dict[str, Any] = {}
            if meta.project_id is not None:
                fields["project_id"] = meta.project_id
            self.tel.emit(
                "dry_run_notify_david", **fields, fact_key=meta.fact_key, kind=meta.kind, text=text
            )
        return DRY_NOTIFY

    def note(self, event: str, **fields: Any) -> None:
        self.tel.emit(event, **fields)


# -- the outcome of one delivery ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class Outcome:
    """What the delivery decided, for the baseline that advances after it."""

    deferrals: tuple[tuple[tuple[str, int], Deferral], ...] = ()
    sent_count: int = 0


def say_once(
    ledger: Ledger,
    outlet: Outlet,
    alert: DavidAlert | None,
    at: datetime,
    *,
    action: str = "notify",
    precheck: bool = True,
    once: bool = True,
) -> NotifyOutcome | None:
    """Send one Telegram, unless its key is already delivered or queued.

    It looks again at the mark and the queue before speaking: a key an earlier phase
    of this same tick already delivered (or queued) is never said twice (§17 note 16).
    With `precheck`, the ledger is checked writable first, so a full disk stops the
    Telegram instead of repeating it every tick (§17 note 24). `once=False` is the
    quota entry notice, whose episode is closed by `quota.ack_notice`, not by a mark.
    """
    if alert is None:
        return None
    if once and (
        ledger.marks.delivered(alert.fact_key) or ledger.alerts.queued(alert.fact_key)
    ):
        return None
    if precheck:
        outlet.checkpoint()
    out = outlet.notify(
        alert.text,
        Meta(
            action=action,
            fact_key=alert.fact_key,
            kind=alert.kind,
            project_id=alert.project_id,
        ),
    )
    if out.status == "ok":
        ledger.record_david_alert(alert.fact_key, kind=alert.kind, at=at, sticky=alert.sticky)
    elif out.status == "failed" and not ledger.alerts.queued(alert.fact_key):
        ledger.alerts.push(
            QueuedAlert(
                fact_key=alert.fact_key,
                text=alert.text,
                queued_at=at,
                kind=alert.kind,
                project_id=alert.project_id,
                sticky=alert.sticky,
            )
        )
    outlet.checkpoint()
    return out


def deliver_remigrated(
    item: Remigrated,
    ledger: Ledger,
    outlet: Outlet,
    tel: Telemetry,
    now: datetime,
) -> None:
    """Sound once per file fingerprint when a v1 state comes back after a migration.

    It runs before AO is read, as it always did: the tick's first write turns that v1
    into v2, so a read that stops the tick must not swallow the warning. The alert
    goes through the persistent David queue, so a Telegram failure is retried next
    tick instead of being lost with the evidence.
    """
    notified = queued = deduped = False
    if not outlet.rehearses:
        if ledger.marks.delivered(item.fact_key) or ledger.alerts.queued(item.fact_key):
            deduped = True
        else:
            out = say_once(
                ledger,
                outlet,
                DavidAlert(item.fact_key, item.text, "remigrated_v1"),
                now,
            )
            notified = out is not None and out.ok
            queued = out is not None and not out.ok
    tel.emit(
        "remigrated_v1",
        ts=format_utc_timestamp(now),
        machine=item.machine,
        fingerprint=item.fingerprint,
        fact_key=item.fact_key,
        notified=notified,
        queued=queued,
        deduped=deduped,
    )


# -- delivering a plan ---------------------------------------------------------------


class _Delivery:
    """One tick's delivery: the plan, the ledger it writes and the outlet it uses."""

    def __init__(
        self,
        plan: Plan,
        ledger: Ledger,
        outlet: Outlet,
        tel: Telemetry,
        *,
        max_unanswered_alerts: int,
    ) -> None:
        self.plan = plan
        self.ledger = ledger
        self.outlet = outlet
        self.tel = tel
        self.max_unanswered_alerts = max_unanswered_alerts
        self.foto = plan.view.foto
        self.now = tel.now()
        self.at = self.foto.captured_at if self.foto is not None else self.now
        self.ts = format_utc_timestamp(self.at)
        self.machine = self.foto.machine if self.foto is not None else ""
        self.sessions: dict[str, SessionSnapshot] = {
            session.id: session for session in (self.foto.sessions if self.foto else ())
        }
        self.deferrals: list[tuple[tuple[str, int], Deferral]] = []
        self.sent = 0
        self.streak_incremented: set[str] = set()

    # -- David ---------------------------------------------------------------------

    def say(
        self,
        alert: DavidAlert | None,
        action: str = "notify",
        at: datetime | None = None,
        *,
        precheck: bool = True,
        once: bool = True,
    ) -> NotifyOutcome | None:
        """Send one Telegram, unless its key is already delivered or queued."""
        out = say_once(
            self.ledger,
            self.outlet,
            alert,
            at if at is not None else self.at,
            action=action,
            precheck=precheck,
            once=once,
        )
        if out is not None and out.ok:
            self.sent += 1
        return out

    def david_event(
        self, out: NotifyOutcome | None, project_id: str | None, kind: str, fact_key: str | None
    ) -> None:
        """The outcome line of a Telegram: nothing for a rehearsal or a skipped key."""
        if out is None or out.status == "dry":
            return
        fields: dict[str, Any] = {"project_id": project_id, "kind": kind, "fact_key": fact_key}
        if not out.ok:
            fields["detail"] = out.detail
        self.tel.emit("notified_david" if out.ok else "notify_david_failed", ts=self.ts, **fields)

    def suppressed(
        self, project_id: str, kind: str, fact_key: str | None = None, **extra: Any
    ) -> None:
        self.tel.emit(
            HoldReason.SILENCED.value,
            ts=self.ts,
            project_id=project_id,
            kind=kind,
            fact_key=fact_key,
            **extra,
        )

    def announce(self, text: str, action: str, fact_key: str, kind: str, project_id: str | None) -> None:
        self.outlet.notify(
            text, Meta(action=action, fact_key=fact_key, kind=kind, project_id=project_id)
        )

    def gaps(self) -> None:
        for gap in self.plan.drift:
            out = self.say(gap.alert)
            self.tel.emit(
                "read_gap",
                ts=self.ts,
                **dict(gap.fields),
                notified=bool(out is not None and out.ok),
            )

    def unreadable(self) -> None:
        for pid in self.plan.unreadable_clears:
            self.ledger.clear_unreadable(pid)
        for pid in self.plan.unreadable_started:
            self.ledger.note_unreadable(pid, self.at)
        for note in self.plan.unreadable:
            key = note.alert.fact_key if note.alert is not None else None
            if note.suppressed:
                self.suppressed(note.project_id, "project_unreadable", key)
                continue
            self.david_event(self.say(note.alert), note.project_id, "project_unreadable", key)

    def nonstandard(self) -> None:
        for note in self.plan.nonstandard:
            if note.suppressed:
                self.suppressed(
                    note.project_id,
                    f"{note.activity}_activity",
                    session_id=note.session_id,
                )
                continue
            if note.alert is not None and self.outlet.rehearses:
                # A rehearsal announces it even while a copy waits in the queue: the
                # queue is only consulted when the Telegram is really attempted.
                self.announce(
                    note.alert.text,
                    "notify",
                    note.alert.fact_key,
                    note.alert.kind,
                    note.alert.project_id,
                )
                continue
            out = self.say(note.alert, at=self.now)
            if out is None:
                continue
            self.tel.emit(
                "nonstandard_session_activity",
                project_id=note.project_id,
                session_id=note.session_id,
                activity=note.activity,
                activity_detail=note.activity_detail,
                notified=out.ok,
            )

    # -- the queue and the provider machine ----------------------------------------

    def quota(self) -> None:
        # The new book and its entry resets land as one write: a tick cut anywhere in
        # this phase still finds the old book, so the next one recomputes the entry and
        # resets the count it never applied. A wait already on disk without the reset
        # would never reset again, and the stale count could silence the project.
        self.ledger.quota = self.plan.quota.book
        for event in self.plan.quota.events:
            self.tel.emit_all((event.to_dict(self.ts),))
            if event.name == "quota_wait_enter":
                # A project entering a wait starts its escalation count over, exactly
                # where the old in-place machine used to reset it.
                self.ledger.attention.reset(event.fields["project_id"])
        for notice in self.plan.quota.notices:
            if self.outlet.rehearses:
                self.ledger.quota = ack_notice(self.ledger.quota, notice.project_id)
                self.announce(
                    notice.text, "quota_notify", notice.fact_key, "quota_wait", notice.project_id
                )
                continue
            # The ledger must be writable before the Telegram goes out (note 24). The
            # acknowledgment goes into the book only after that, so the save that
            # follows the send is the one that remembers it (PR6).
            self.outlet.checkpoint()
            self.ledger.quota = ack_notice(self.ledger.quota, notice.project_id)
            if self.outlet.silenced(notice.project_id):
                self.tel.emit(
                    "quota_notice_silenced",
                    ts=self.ts,
                    project_id=notice.project_id,
                    kind="quota_wait",
                )
                continue
            out = self.say(
                DavidAlert(notice.fact_key, notice.text, "quota_wait", notice.project_id),
                action="quota_notify",
                precheck=False,
                once=False,
            )
            self.david_event(out, notice.project_id, "quota_wait", notice.fact_key)
        for pid in sorted(self.plan.quota.blocked):
            held = self.plan.quota.book.get(pid)
            if held is None:
                continue
            self.outlet.note(
                "dry_run_quota_hold",
                project_id=pid,
                resume_at=(
                    format_utc_timestamp(held.resume_at) if held.resume_at is not None else None
                ),
                next_check=format_utc_timestamp(held.next_check),
            )

    def wake(self) -> None:
        for event in self.plan.wake:
            if event.outcome == "confirmed":
                self.ledger.attention.confirmed(event.project_id)
                self.tel.emit(
                    "wake_confirmed",
                    ts=self.ts,
                    project_id=event.project_id,
                    orch_id=event.orch_id,
                    fact_key=event.fact_key,
                    turn_id=event.turn_id,
                    wake_latency_s=event.wake_latency_s,
                )
            else:
                self.ledger.attention.forget(event.project_id)
                self.tel.emit(
                    "wake_failed_quota" if event.quota_failed else "wake_failed",
                    ts=self.ts,
                    project_id=event.project_id,
                    orch_id=event.orch_id,
                    fact_key=event.fact_key,
                    turn_id=event.turn_id,
                    detail=event.detail,
                )

    # -- the notices ---------------------------------------------------------------

    def held_events(self) -> None:
        for item in self.plan.held:
            self.tel.emit(
                item.reason.value,
                ts=self.ts,
                project_id=item.hecho.project_id,
                kind=item.hecho.kind,
                fact_key=item.hecho.fact_key,
            )
        kept = set(self.plan.held_ci) | {edge for edge, _reason in self.plan.ci_holds}
        for pid, pr in sorted(kept):
            self.tel.emit("held_ci_done", ts=self.ts, project_id=pid, pr=pr)

    def notices(self) -> None:
        for item in self.plan.notices:
            if isinstance(item, DavidAlert):
                pid, kind_label, notice_key = item.project_id, item.kind, item.fact_key
            else:
                pid = item.notice.project_id
                kind_label, notice_key = item.notice.kind_label, item.notice.fact_key
            if self.outlet.silenced(pid or ""):
                # Silenced earlier in this same tick by an escalation: one escalation per
                # project, and its remaining notices wait like any silenced fact (B4).
                self.defer_notice(item, HoldReason.SILENCED)
                self.suppressed(pid or "", kind_label, notice_key)
                continue
            if isinstance(item, DavidAlert):
                self.david_notice(item)
            else:
                self.orchestrator_notice(item, kind_label, notice_key)

    def david_notice(self, alert: DavidAlert) -> None:
        if self.outlet.rehearses:
            self.announce(
                alert.text, "notify", alert.fact_key, alert.kind, alert.project_id
            )
            return
        self.david_event(
            self.say(alert), alert.project_id, alert.kind, alert.fact_key
        )

    def orchestrator_notice(self, item: PlannedNotice, kind_label: str, notice_key: str) -> None:
        pid = item.notice.project_id
        orch = self.sessions.get(item.notice.orchestrator_id or "")
        if orch is None:
            return
        if orch.activity != "idle":
            event_name = "deferred_active" if orch.activity == "active" else "deferred_not_idle"
            fields: dict[str, Any] = {
                "project_id": pid,
                "orch_id": orch.id,
                "kind": kind_label,
                "fact_key": notice_key,
            }
            if event_name == "deferred_not_idle":
                fields["activity"] = orch.activity
            self.tel.emit(event_name, ts=self.ts, **fields)
            self.defer_notice(item, Deferral.ORCH_BUSY)
            return
        if item.recovery_cid is not None and self.recover(item, orch, kind_label, notice_key):
            return
        if self.escalates(item):
            self.escalate(item, orch, kind_label, notice_key)
            return
        self.send_notice(item, orch, kind_label, notice_key)

    def recover(
        self, item: PlannedNotice, orch: SessionSnapshot, kind_label: str, notice_key: str
    ) -> bool:
        """Try `--recover-only`; True when this notice is done with the tick."""
        cid = item.recovery_cid or ""
        keys = item.keys
        covered = self.ledger.marks.covered(keys[0], keys)
        meta = Meta(
            action="recover",
            fact_key=notice_key,
            kind=kind_label,
            project_id=item.notice.project_id,
            orch_id=orch.id,
            client_message_id=cid,
        )
        if self.outlet.rehearses:
            self.outlet.send(orch.id, "", client_message_id=cid, recover_only=True, meta=meta)
            return True
        self.outlet.checkpoint()
        out = self.outlet.send(orch.id, "", client_message_id=cid, recover_only=True, meta=meta)
        if out.ok:
            self.confirm(item, orch, notice_key, cid=cid, covered=covered)
            self.tel.emit(
                "recovered",
                ts=self.ts,
                project_id=item.notice.project_id,
                orch_id=orch.id,
                kind=kind_label,
                fact_key=notice_key,
                client_message_id=cid,
            )
            return True
        self.tel.emit(
            "recover_error",
            ts=self.ts,
            project_id=item.notice.project_id,
            orch_id=orch.id,
            kind=kind_label,
            fact_key=notice_key,
            client_message_id=cid,
            returncode=out.returncode,
            detail=out.detail,
        )
        failures = self.ledger.marks.bump_recover_failures(keys)
        if out.cid_not_found or failures >= 2:
            self.ledger.marks.forget(keys)
            self.outlet.checkpoint()
            return False
        self.outlet.checkpoint()
        self.defer_notice(item, Deferral.RECOVER_TRANSIENT)
        return True

    def escalates(self, item: PlannedNotice) -> bool:
        pid = item.notice.project_id
        return (
            pid not in self.streak_incremented
            and item.notice.counts_toward_streak
            and self.ledger.attention.streak(pid) >= self.max_unanswered_alerts
        )

    def escalate(
        self, item: PlannedNotice, orch: SessionSnapshot, kind_label: str, notice_key: str
    ) -> None:
        pid = item.notice.project_id
        reason = "orch_unresponsive_2_alerts"
        if self.outlet.rehearses:
            self.outlet.notify(
                "",
                Meta(
                    action="escalation",
                    fact_key=notice_key,
                    kind=kind_label,
                    project_id=pid,
                    orch_id=orch.id,
                    reason=reason,
                ),
            )
            return
        streak_count = self.ledger.attention.streak(pid)
        friendly = _friendly_machine_name(self.machine)
        text = (
            f"Timbre en {friendly}, proyecto {pid}.\n"
            f"El coordinador no respondió después de {streak_count} avisos seguidos. "
            f"Pausé las alertas de este proyecto. "
            f"Revisa Agent Orchestrator en {friendly} y reactívalo con timbre silence rm {pid}."
        )
        out = self.say(
            DavidAlert(
                timbre_keys.escalation(pid, self.at),
                text,
                "escalated_unresponsive",
                pid,
            )
        )
        self.outlet.silence(pid, reason, self.at)
        self.outlet.checkpoint()
        self.tel.emit(
            "escalated_unresponsive",
            ts=self.ts,
            project_id=pid,
            orch_id=orch.id,
            kind=kind_label,
            fact_key=notice_key,
            reason=reason,
            notified=bool(out is not None and out.ok),
        )
        self.defer_notice(item, Deferral.ESCALATED)

    def send_notice(
        self, item: PlannedNotice, orch: SessionSnapshot, kind_label: str, notice_key: str
    ) -> None:
        pid = item.notice.project_id
        cid = fact_client_message_id(notice_key)
        message = format_notice_message(item.notice)
        meta = Meta(
            action="send",
            fact_key=notice_key,
            kind=kind_label,
            project_id=pid,
            orch_id=orch.id,
            client_message_id=cid,
        )
        if self.outlet.rehearses:
            self.outlet.send(
                orch.id, message, client_message_id=cid, recover_only=False, meta=meta
            )
            return
        # Write-ahead pending_send before invoking `ao send`
        self.ledger.marks.begin(
            item.keys,
            cid=cid,
            orch_id=orch.id,
            at=self.at,
            covered=item.keys,
            spoken_for=item.spoken_for,
            anchors=item.anchors,
        )
        self.outlet.checkpoint()
        out = self.outlet.send(
            orch.id, message, client_message_id=cid, recover_only=False, meta=meta
        )
        if out.ok:
            self.confirm(item, orch, notice_key, cid=cid, keys=item.keys)
            self.tel.emit(
                "sent",
                ts=self.ts,
                project_id=pid,
                orch_id=orch.id,
                kind=kind_label,
                fact_key=notice_key,
                client_message_id=cid,
            )
            return
        self.tel.emit(
            "send_error",
            ts=self.ts,
            project_id=pid,
            orch_id=orch.id,
            kind=kind_label,
            fact_key=notice_key,
            client_message_id=cid,
            returncode=out.returncode,
            detail=out.detail,
        )
        self.defer_notice(item, Deferral.SEND_ERROR)

    def confirm(
        self,
        item: PlannedNotice,
        orch: SessionSnapshot,
        notice_key: str,
        *,
        cid: str,
        covered: tuple[str, ...] = (),
        keys: tuple[str, ...] = (),
    ) -> None:
        """Record a delivered notice: its marks, its anchors, the streak and the check."""
        pid = item.notice.project_id
        for group in (covered, keys):
            if not group:
                continue
            self.ledger.marks.confirm(group, cid=cid, orch_id=orch.id, at=self.at)
            self.ledger.absorb_anchors(group, at=self.at)
        counts = item.notice.counts_toward_streak and pid not in self.streak_incremented
        self.ledger.attention.note_sent(
            pid,
            WakeCheck(orch_id=orch.id, fact_key=notice_key, sent_at=self.at),
            counts=counts,
        )
        if counts:
            self.streak_incremented.add(pid)
        self.outlet.checkpoint()
        self.sent += 1

    def defer_notice(
        self, item: PlannedNotice | DavidAlert, reason: HoldReason | Deferral
    ) -> None:
        if isinstance(item, DavidAlert):
            return
        for hecho in item.notice.facts:
            edge = ci_edge(hecho)
            if edge is not None:
                self.deferrals.append((edge, reason))  # type: ignore[arg-type]


def execute(
    plan: Plan,
    ledger: Ledger,
    outlet: Outlet,
    tel: Telemetry,
    config: "TickConfig",
) -> Outcome:
    """Deliver the plan in the tick's order, writing the ledger through the outlet."""
    delivery = _Delivery(
        plan, ledger, outlet, tel, max_unanswered_alerts=config.max_unanswered_alerts
    )
    # The baseline and the anchors are already decided; the quota book is not installed
    # yet: it goes in with its entry resets, as one write, at the provider phase (see
    # `_Delivery.quota`). A tick cut before that leaves the old book on disk, so the
    # next one recomputes the entry and applies the reset it never applied.
    ledger.baseline = plan.baseline
    ledger.f1_anchors = dict(plan.anchors)
    delivery.gaps()
    delivery.unreadable()
    if plan.reports_error:
        tel.emit("reports_unreadable", ts=delivery.ts, detail=plan.reports_error)
    delivery.nonstandard()
    retry_alerts(
        ledger,
        outlet,
        tel,
        AlertPhase.AFTER_FOTO,
        RetryContext(
            only=plan.view.only,
            unread=plan.view.unread,
            silenced=outlet.silenced_projects(),
            live_orchestrators=frozenset(
                session.project_id
                for session in (delivery.foto.sessions if delivery.foto else ())
                if session.role == "orchestrator" and not session.is_terminated
            ),
        ),
    )
    delivery.quota()
    retry_alerts(
        ledger,
        outlet,
        tel,
        AlertPhase.AFTER_QUOTA,
        RetryContext(
            only=plan.view.only,
            unread=plan.view.unread,
            silenced=outlet.silenced_projects(),
            blocked=frozenset(plan.quota.blocked),
        ),
    )
    delivery.wake()
    tel.emit_all(plan.cut_events)
    delivery.held_events()
    delivery.notices()
    return Outcome(deferrals=tuple(delivery.deferrals), sent_count=delivery.sent)


# -- the queued Telegrams -------------------------------------------------------------


def retry_alerts(
    ledger: Ledger,
    outlet: Outlet,
    tel: Telemetry,
    phase: AlertPhase,
    ctx: RetryContext,
) -> None:
    """Try the queued alerts whose phase is `phase`, in queue order.

    Every alert leaves the queue, and the ledger is written, as soon as it is sent or
    discarded: a tick that dies before the next one does not repeat the Telegram it
    already delivered (§17 note 24). An alert that is not sent stays in its place, so
    the order David sees never depends on which phase touched it. A rehearsal retries
    nothing: the tick it announces is the one that would.
    """
    if outlet.rehearses or not ledger.alerts:
        return
    for decision in ledger.alerts.due(phase, ctx).decisions:
        item = decision.alert
        if decision.action is RetryAction.WAIT:
            continue
        if decision.action is RetryAction.DROP:
            _dequeue(ledger, item)
            if decision.reason is not None:
                tel.emit(
                    decision.reason,
                    fact_key=item.fact_key,
                    project_id=item.project_id,
                    kind=item.kind,
                )
            outlet.checkpoint()
            continue
        outlet.checkpoint()
        out = outlet.notify(
            item.text,
            Meta(
                action="notify",
                fact_key=item.fact_key,
                kind=item.kind or "retry",
                project_id=item.project_id,
            ),
        )
        if not out.ok:
            tel.emit(
                "david_retry_failed",
                fact_key=item.fact_key,
                project_id=item.project_id,
                detail=out.detail,
            )
            continue
        ledger.record_david_alert(
            item.fact_key, kind=item.kind or "retry", at=tel.now(), sticky=item.sticky
        )
        _dequeue(ledger, item)
        outlet.checkpoint()
        tel.emit("david_retry_sent", fact_key=item.fact_key, project_id=item.project_id)


def _dequeue(ledger: Ledger, item: QueuedAlert) -> None:
    """Take this one alert out of the queue, leaving the rest in their order."""
    ledger.alerts.replace([alert for alert in ledger.alerts.entries() if alert is not item])
