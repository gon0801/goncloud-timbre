"""Deliver a `Plan`: the only place that touches the world.

`decide` said what this tick does, down to the action each notice becomes; this
module does it in the order the tick has always used (plan §3.3): the state that
came back to v1, the gaps a broken contract explained, a project unread for ten
minutes, a session in an unknown activity, the queued Telegrams of each phase, the
provider machine, the wake notices, the facts a filter held, and the notices
themselves with `ao send`, `--recover-only`, the Telegram to David and the
escalation exactly as they used to go out.

`Outlet` is the only difference between a real tick and a rehearsal: `RealOutlet`
runs the action and saves the ledger; `DryOutlet` announces the same action with
`dry_run_*` and saves nothing. So `TickEnv` picks one, once, and neither this
module nor `decide` ever asks whether the tick is a rehearsal.

`checkpoint()` runs before and after every external action, which is what protects a
crashed tick and what stops a full disk from repeating a Telegram every tick (plan
§17 notes 16 and 24). Before each Telegram, the outlet looks again at the mark and
the queue: a key already delivered or queued is never said twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from timbre.decide import Plan, ci_kept_by
from timbre.ledger import AlertPhase, Ledger, RetryContext, WakeCheck
from timbre.models import Deferral, HoldReason, format_utc_timestamp
from timbre.outlets import Meta, NotifyOutcome, Outlet
from timbre.plan import (
    DavidAlert,
    DeferNoticeAction,
    EscalateNoticeAction,
    Notice,
    NotifyDavidAction,
    RecoverNoticeAction,
    Remigrated,
    SendNoticeAction,
)
from timbre.quota import ack_notice
from timbre.store import Telemetry

if TYPE_CHECKING:  # the tick owns the config and imports this module
    from timbre.tick import TickConfig

# -- the outcome of one delivery ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class Outcome:
    """What the delivery decided, for the baseline that advances after it."""

    kept_ci: frozenset[tuple[str, int]] = frozenset()
    sent_count: int = 0


def say_once(
    outlet: Outlet,
    alert: DavidAlert | None,
    at: datetime,
    *,
    action: str = "notify",
    precheck: bool = True,
    once: bool = True,
) -> NotifyOutcome | None:
    """Send one Telegram, unless its key is already delivered or queued.

    It is the filtering half of the old in-place `say_once`: the outlet checks the
    mark and the queue again before speaking, so a key an earlier phase of this
    same tick already delivered (or queued) is never said twice (§17 note 16). With
    `precheck`, the ledger is checked writable first, so a full disk stops the
    Telegram instead of repeating it every tick (§17 note 24). `once=False` is the
    quota entry notice, whose episode is closed by `quota.ack_notice`, not by a mark.
    """
    return outlet.notify_once(alert, at, action=action, precheck=precheck, once=once)


def deliver_remigrated(
    item: Remigrated,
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
    notified, queued, deduped = outlet.deliver_remigrated(item, now)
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

    def __init__(self, plan: Plan, ledger: Ledger, outlet: Outlet, tel: Telemetry) -> None:
        self.plan = plan
        self.ledger = ledger
        self.outlet = outlet
        self.tel = tel
        self.foto = plan.view.foto
        self.now = tel.now()
        self.at = self.foto.captured_at if self.foto is not None else self.now
        self.ts = format_utc_timestamp(self.at)
        self.kept_ci: set[tuple[str, int]] = set(plan.kept_ci)
        self.sent = 0
        self.streak_incremented: set[str] = set()
        self.escalated: set[str] = set()
        # The silences the tick opened with, read once: B4 adds the projects it
        # escalates to them and never asks the outlet, which only writes the silence.
        self.silenced_at_start = outlet.silenced_projects()

    # -- David ---------------------------------------------------------------------

    def _say(self, alert: DavidAlert | None, at: datetime) -> NotifyOutcome | None:
        """A Telegram that filters the mark and the queue, in either mode."""
        out = say_once(self.outlet, alert, at)
        if out is not None and out.ok:
            self.sent += 1
        return out

    def _notify_david(self, alert: DavidAlert | None, at: datetime) -> NotifyOutcome | None:
        """A Telegram that a rehearsal announces without consulting the queue."""
        out = self.outlet.notify_david(alert, at)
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

    def gaps(self) -> None:
        for gap in self.plan.drift:
            out = self._say(gap.alert, self.at)
            self.tel.emit(
                "read_gap",
                ts=self.ts,
                **dict(gap.fields),
                notified=bool(out is not None and out.ok),
            )

    def unreadable(self) -> None:
        unreadable = self.plan.unreadable
        for pid in unreadable.cleared:
            self.ledger.clear_unreadable(pid)
        for pid in unreadable.started:
            self.ledger.note_unreadable(pid, self.at)
        for note in unreadable.notes:
            key = note.alert.fact_key if note.alert is not None else None
            if note.suppressed:
                self.suppressed(note.project_id, "project_unreadable", key)
                continue
            self.david_event(self._say(note.alert, self.at), note.project_id, "project_unreadable", key)

    def nonstandard(self) -> None:
        for note in self.plan.nonstandard.notes:
            if note.suppressed:
                self.suppressed(
                    note.project_id,
                    f"{note.activity}_activity",
                    session_id=note.session_id,
                )
                continue
            out = self._notify_david(note.alert, self.now)
            if out is None or out.status == "dry":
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
        for notice in self.plan.quota_notices:
            if notice.suppressed:
                # The project is silenced: its wait is acknowledged without a Telegram,
                # with the write-ahead save and the ack the real outlet used to do
                # before dropping the notice, so it is not left pending.
                self.outlet.checkpoint()
                self.ledger.quota = ack_notice(self.ledger.quota, notice.project_id)
                self.tel.emit(
                    "quota_notice_silenced",
                    ts=self.ts,
                    project_id=notice.project_id,
                    kind="quota_wait",
                    fact_key=notice.fact_key,
                )
                continue
            out = self.outlet.notify_quota(notice, self.at)
            if out is not None and out.ok:
                self.sent += 1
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

    def notice_event(
        self,
        event: str,
        project_id: str,
        orch_id: str,
        kind: str,
        fact_key: str,
        *,
        client_message_id: str | None = None,
        **extra: Any,
    ) -> None:
        """Emit a notice event with the fields every one of them carries, in order."""
        fields: dict[str, Any] = {
            "project_id": project_id,
            "orch_id": orch_id,
            "kind": kind,
            "fact_key": fact_key,
        }
        if client_message_id is not None:
            fields["client_message_id"] = client_message_id
        fields.update(extra)
        self.tel.emit(event, ts=self.ts, **fields)

    def held_events(self) -> None:
        for item in self.plan.held:
            self.tel.emit(
                item.reason.value,
                ts=self.ts,
                project_id=item.hecho.project_id,
                kind=item.hecho.kind,
                fact_key=item.hecho.fact_key,
            )
        kept = self.plan.kept_ci
        for pid, pr in sorted(kept):
            self.tel.emit("held_ci_done", ts=self.ts, project_id=pid, pr=pr)

    def notices(self) -> None:
        for action in self.plan.notices:
            pid = action.project_id or ""
            if pid in self.escalated or pid in self.silenced_at_start:
                # Silenced earlier in this same tick by an escalation, or already
                # silenced when the tick opened: one escalation per project, and its
                # remaining notices wait like any silenced fact (B4).
                self.defer(action, HoldReason.SILENCED)
                self.suppressed(pid, action.kind_label, action.fact_key)
                continue
            match action:
                case NotifyDavidAction():
                    self.david_event(
                        self._notify_david(action.alert, self.at),
                        action.project_id,
                        action.kind_label,
                        action.fact_key,
                    )
                case DeferNoticeAction():
                    self.defer_notice(action)
                case RecoverNoticeAction():
                    self.recover(action)
                case EscalateNoticeAction():
                    self.escalate(action)
                case SendNoticeAction():
                    self.send_notice(action)

    def defer_notice(self, action: DeferNoticeAction) -> None:
        extra = (
            {"activity": action.activity}
            if action.event_name == "deferred_not_idle"
            else {}
        )
        self.notice_event(
            action.event_name,
            action.project_id,
            action.orch_id,
            action.kind_label,
            action.fact_key,
            **extra,
        )
        self.defer(action, action.reason)

    def recover(self, action: RecoverNoticeAction) -> None:
        """Try `--recover-only`; either finish, defer, or run the fallback."""
        cid = action.cid
        covered = self.ledger.marks.covered(action.keys[0], action.keys)
        meta = Meta(
            action="recover",
            fact_key=action.fact_key,
            kind=action.kind_label,
            project_id=action.project_id,
            orch_id=action.orch_id,
            client_message_id=cid,
        )
        self.outlet.checkpoint()
        out = self.outlet.send(
            action.orch_id, "", client_message_id=cid, recover_only=True, meta=meta
        )
        if out.status == "dry":
            return
        if out.ok:
            self.confirm(action.notice, action.orch_id, action.fact_key, cid=cid, covered=covered)
            self.notice_event(
                "recovered",
                action.project_id,
                action.orch_id,
                action.kind_label,
                action.fact_key,
                client_message_id=cid,
            )
            return
        self.notice_event(
            "recover_error",
            action.project_id,
            action.orch_id,
            action.kind_label,
            action.fact_key,
            client_message_id=cid,
            returncode=out.returncode,
            detail=out.detail,
        )
        failures = self.ledger.marks.bump_recover_failures(action.keys)
        if out.cid_not_found or failures >= 2:
            self.ledger.marks.forget(action.keys)
            self.outlet.checkpoint()
            self.dispatch(action.fallback)
            return
        self.outlet.checkpoint()
        self.defer(action, Deferral.RECOVER_TRANSIENT)

    def escalate(self, action: EscalateNoticeAction) -> None:
        if action.project_id in self.streak_incremented:
            # An earlier notice of the same project already counted this tick: the
            # escalation would be the double one B4 forbids, so the send replaces it.
            self.send_notice(action.send_if_streak_moved)
            return
        # B4's memory for the rest of the tick. A real outlet writes the silence too;
        # a rehearsal does not, and must not need that write to decide the same.
        self.escalated.add(action.project_id)
        out = self.outlet.escalate(action, self.at)
        if out is not None and out.status == "dry":
            return
        notified = bool(out is not None and out.ok)
        if notified:
            self.sent += 1
        self.notice_event(
            "escalated_unresponsive",
            action.project_id,
            action.orch_id,
            action.kind_label,
            action.fact_key,
            reason=action.reason,
            notified=notified,
        )
        self.defer(action, Deferral.ESCALATED)

    def send_notice(self, action: SendNoticeAction) -> None:
        out = self.outlet.send_notice(action, self.at)
        if out.status == "dry":
            return
        if out.ok:
            self.confirm(
                action.notice, action.orch_id, action.fact_key, cid=action.cid, keys=action.keys
            )
            self.notice_event(
                "sent",
                action.project_id,
                action.orch_id,
                action.kind_label,
                action.fact_key,
                client_message_id=action.cid,
            )
            return
        self.notice_event(
            "send_error",
            action.project_id,
            action.orch_id,
            action.kind_label,
            action.fact_key,
            client_message_id=action.cid,
            returncode=out.returncode,
            detail=out.detail,
        )
        self.defer(action, Deferral.SEND_ERROR)

    def dispatch(self, action: SendNoticeAction | EscalateNoticeAction) -> None:
        match action:
            case EscalateNoticeAction():
                self.escalate(action)
            case SendNoticeAction():
                self.send_notice(action)

    def confirm(
        self,
        notice: Notice,
        orch_id: str,
        fact_key: str,
        *,
        cid: str,
        covered: tuple[str, ...] = (),
        keys: tuple[str, ...] = (),
    ) -> None:
        """Record a delivered notice: its marks, its anchors, the streak and the check."""
        pid = notice.project_id
        for group in (covered, keys):
            if not group:
                continue
            self.ledger.marks.confirm(group, cid=cid, orch_id=orch_id, at=self.at)
            self.ledger.absorb_anchors(group, at=self.at)
        counts = notice.counts_toward_streak and pid not in self.streak_incremented
        self.ledger.attention.note_sent(
            pid,
            WakeCheck(orch_id=orch_id, fact_key=fact_key, sent_at=self.at),
            counts=counts,
        )
        if counts:
            self.streak_incremented.add(pid)
        self.outlet.checkpoint()
        self.sent += 1

    def defer(
        self,
        action: NotifyDavidAction | DeferNoticeAction | SendNoticeAction | EscalateNoticeAction
        | RecoverNoticeAction,
        reason: HoldReason | Deferral,
    ) -> None:
        """Keep the CI edges a hold or deferral defends, as the F2b row decides."""
        self.kept_ci.update(ci_kept_by(reason, action.ci_edges))


def execute(
    plan: Plan,
    ledger: Ledger,
    outlet: Outlet,
    tel: Telemetry,
    config: "TickConfig",
) -> Outcome:
    """Deliver the plan in the tick's order, writing the ledger through the outlet."""
    delivery = _Delivery(plan, ledger, outlet, tel)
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
    outlet.retry_alerts(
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
        tel,
    )
    delivery.quota()
    outlet.retry_alerts(
        AlertPhase.AFTER_QUOTA,
        RetryContext(
            only=plan.view.only,
            unread=plan.view.unread,
            silenced=outlet.silenced_projects(),
            blocked=frozenset(plan.quota.blocked),
        ),
        tel,
    )
    delivery.wake()
    tel.emit_all(plan.cut_events)
    delivery.held_events()
    delivery.notices()
    return Outcome(kept_ci=frozenset(delivery.kept_ci), sent_count=delivery.sent)
