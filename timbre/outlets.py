"""The two outlets: the only place an external action actually happens.

`RealOutlet` runs the guarded `ao send`, sends the Telegram and saves the ledger;
`DryOutlet` announces the same action with `dry_run_*` and writes nothing. The
delivery asks for the action, never whether this tick is a rehearsal: each outlet
carries the whole semantics of its side, so `dry_run` is decided once, by the outlet
`TickEnv` picked (plan §3.2, §5 #2).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from timbre.ao import (
    AO_SEND_TIMEOUT_SECONDS,
    AoClient,
    cmd_detail as _first_line,
    is_cid_not_found as _is_cid_not_found,
)
from timbre.guard import ActionGuard, Notifier
from timbre.ledger import AlertPhase, Ledger, QueuedAlert, RetryAction, RetryContext
from timbre.plan import (
    DavidAlert,
    EscalateNoticeAction,
    Remigrated,
    SendNoticeAction,
)
from timbre.quota import EntryNotice, ack_notice
from timbre.store import SilenceStore, Telemetry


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

    def send(
        self,
        session_id: str,
        message: str,
        *,
        client_message_id: str,
        recover_only: bool,
        meta: Meta,
    ) -> SendOutcome: ...

    def send_notice(self, action: SendNoticeAction, at: datetime) -> SendOutcome: ...

    def notify(self, text: str, meta: Meta) -> NotifyOutcome: ...

    def notify_once(
        self,
        alert: DavidAlert | None,
        at: datetime,
        *,
        action: str = "notify",
        precheck: bool = True,
        once: bool = True,
    ) -> NotifyOutcome | None: ...

    def notify_david(
        self,
        alert: DavidAlert | None,
        at: datetime,
        *,
        action: str = "notify",
        precheck: bool = True,
        once: bool = True,
    ) -> NotifyOutcome | None: ...

    def notify_quota(
        self, notice: EntryNotice, at: datetime, tel: Telemetry, ts: str
    ) -> NotifyOutcome | None: ...

    def escalate(self, action: EscalateNoticeAction, at: datetime) -> NotifyOutcome | None: ...

    def deliver_remigrated(
        self, item: Remigrated, at: datetime
    ) -> tuple[bool, bool, bool]: ...

    def retry_alerts(
        self, phase: AlertPhase, ctx: RetryContext, tel: Telemetry
    ) -> None: ...

    def silenced(self, project_id: str) -> bool: ...

    def silenced_projects(self) -> frozenset[str]: ...

    def silence(self, project_id: str, reason: str, at: datetime) -> None: ...

    def checkpoint(self) -> None: ...

    def note(self, event: str, **fields: Any) -> None: ...


class _Channel:
    """What both outlets share: the guard, the AO binary and the silenced projects."""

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
    """Runs the action; the ledger is saved before and after it."""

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

    def notify_once(
        self,
        alert: DavidAlert | None,
        at: datetime,
        *,
        action: str = "notify",
        precheck: bool = True,
        once: bool = True,
    ) -> NotifyOutcome | None:
        """Send one Telegram unless its key is already delivered or queued."""
        if alert is None:
            return None
        if once and (
            self.ledger.marks.delivered(alert.fact_key)
            or self.ledger.alerts.queued(alert.fact_key)
        ):
            return None
        if precheck:
            self.checkpoint()
        out = self.notify(
            alert.text,
            Meta(
                action=action,
                fact_key=alert.fact_key,
                kind=alert.kind,
                project_id=alert.project_id,
            ),
        )
        if out.status == "ok":
            self.ledger.record_david_alert(
                alert.fact_key, kind=alert.kind, at=at, sticky=alert.sticky
            )
        elif out.status == "failed" and not self.ledger.alerts.queued(alert.fact_key):
            self.ledger.alerts.push(
                QueuedAlert(
                    fact_key=alert.fact_key,
                    text=alert.text,
                    queued_at=at,
                    kind=alert.kind,
                    project_id=alert.project_id,
                    sticky=alert.sticky,
                )
            )
        self.checkpoint()
        return out

    def notify_david(
        self,
        alert: DavidAlert | None,
        at: datetime,
        *,
        action: str = "notify",
        precheck: bool = True,
        once: bool = True,
    ) -> NotifyOutcome | None:
        return self.notify_once(
            alert, at, action=action, precheck=precheck, once=once
        )

    def notify_quota(
        self, notice: EntryNotice, at: datetime, tel: Telemetry, ts: str
    ) -> NotifyOutcome | None:
        # The ledger must be writable before the Telegram goes out (note 24). The
        # acknowledgment goes into the book only after that, so the save that follows
        # the send is the one that remembers it.
        self.checkpoint()
        self.ledger.quota = ack_notice(self.ledger.quota, notice.project_id)
        if self.silenced(notice.project_id):
            tel.emit(
                "quota_notice_silenced",
                ts=ts,
                project_id=notice.project_id,
                kind="quota_wait",
            )
            return None
        return self.notify_once(
            DavidAlert(notice.fact_key, notice.text, "quota_wait", notice.project_id),
            at,
            action="quota_notify",
            precheck=False,
            once=False,
        )

    def escalate(self, action: EscalateNoticeAction, at: datetime) -> NotifyOutcome | None:
        out = self.notify_once(action.alert, at)
        self.silence(action.project_id, action.reason, at)
        self.checkpoint()
        return out

    def send_notice(self, action: SendNoticeAction, at: datetime) -> SendOutcome:
        # Write-ahead pending_send before invoking `ao send`.
        self.ledger.marks.begin(
            action.keys,
            cid=action.cid,
            orch_id=action.orch_id,
            at=at,
            covered=action.keys,
            spoken_for=action.spoken_for,
            anchors=action.anchors,
        )
        self.checkpoint()
        return self.send(
            action.orch_id,
            action.message,
            client_message_id=action.cid,
            recover_only=False,
            meta=Meta(
                action="send",
                fact_key=action.fact_key,
                kind=action.kind_label,
                project_id=action.project_id,
                orch_id=action.orch_id,
                client_message_id=action.cid,
            ),
        )

    def deliver_remigrated(self, item: Remigrated, at: datetime) -> tuple[bool, bool, bool]:
        if self.ledger.marks.delivered(item.fact_key) or self.ledger.alerts.queued(
            item.fact_key
        ):
            return (False, False, True)
        out = self.notify_once(
            DavidAlert(item.fact_key, item.text, "remigrated_v1"), at
        )
        if out is None:
            return (False, False, True)
        return (out.ok, not out.ok, False)

    def retry_alerts(
        self, phase: AlertPhase, ctx: RetryContext, tel: Telemetry
    ) -> None:
        """Try the queued alerts whose phase is `phase`, in queue order.

        Every alert leaves the queue, and the ledger is written, as soon as it is sent
        or discarded: a tick that dies before the next one does not repeat the
        Telegram it already delivered (§17 note 24). An alert that is not sent stays
        in its place, so the order David sees never depends on which phase touched it.
        """
        if not self.ledger.alerts:
            return
        for decision in self.ledger.alerts.due(phase, ctx).decisions:
            item = decision.alert
            if decision.action is RetryAction.WAIT:
                continue
            if decision.action is RetryAction.DROP:
                _dequeue(self.ledger, item)
                if decision.reason is not None:
                    tel.emit(
                        decision.reason,
                        fact_key=item.fact_key,
                        project_id=item.project_id,
                        kind=item.kind,
                    )
                self.checkpoint()
                continue
            self.checkpoint()
            out = self.notify(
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
            self.ledger.record_david_alert(
                item.fact_key, kind=item.kind or "retry", at=tel.now(), sticky=item.sticky
            )
            _dequeue(self.ledger, item)
            self.checkpoint()
            tel.emit("david_retry_sent", fact_key=item.fact_key, project_id=item.project_id)

    def silence(self, project_id: str, reason: str, at: datetime) -> None:
        self.silence_store.add(project_id, reason, at)
        self.silence_store.save(self.silence_path)

    def checkpoint(self) -> None:
        self.ledger.save(self.state_path)


class DryOutlet(_Channel):
    """Announces the action with `dry_run_*` and writes nothing."""

    def __init__(
        self,
        *,
        guard: ActionGuard,
        ao_bin: str,
        tel: Telemetry,
        silence: SilenceStore,
        ledger: Ledger,
    ) -> None:
        super().__init__(guard=guard, ao_bin=ao_bin, silence=silence)
        self.tel = tel
        self.ledger = ledger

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

    def notify_once(
        self,
        alert: DavidAlert | None,
        at: datetime,
        *,
        action: str = "notify",
        precheck: bool = True,
        once: bool = True,
    ) -> NotifyOutcome | None:
        # The gaps and a project unread filter their mark and their queue even in a
        # rehearsal, exactly as the real Telegram would.
        if alert is None:
            return None
        if once and (
            self.ledger.marks.delivered(alert.fact_key)
            or self.ledger.alerts.queued(alert.fact_key)
        ):
            return None
        return self.notify(
            alert.text,
            Meta(
                action=action,
                fact_key=alert.fact_key,
                kind=alert.kind,
                project_id=alert.project_id,
            ),
        )

    def notify_david(
        self,
        alert: DavidAlert | None,
        at: datetime,
        *,
        action: str = "notify",
        precheck: bool = True,
        once: bool = True,
    ) -> NotifyOutcome | None:
        # A rehearsal announces it even while a copy waits in the queue: the queue is
        # only consulted when the Telegram is really attempted.
        if alert is None:
            return None
        return self.notify(
            alert.text,
            Meta(
                action=action,
                fact_key=alert.fact_key,
                kind=alert.kind,
                project_id=alert.project_id,
            ),
        )

    def notify_quota(
        self, notice: EntryNotice, at: datetime, tel: Telemetry, ts: str
    ) -> NotifyOutcome | None:
        self.ledger.quota = ack_notice(self.ledger.quota, notice.project_id)
        return self.notify(
            notice.text,
            Meta(
                action="quota_notify",
                fact_key=notice.fact_key,
                kind="quota_wait",
                project_id=notice.project_id,
            ),
        )

    def escalate(self, action: EscalateNoticeAction, at: datetime) -> NotifyOutcome | None:
        return self.notify(
            "",
            Meta(
                action="escalation",
                fact_key=action.fact_key,
                kind=action.kind_label,
                project_id=action.project_id,
                orch_id=action.orch_id,
                reason=action.reason,
            ),
        )

    def send_notice(self, action: SendNoticeAction, at: datetime) -> SendOutcome:
        return self.send(
            action.orch_id,
            action.message,
            client_message_id=action.cid,
            recover_only=False,
            meta=Meta(
                action="send",
                fact_key=action.fact_key,
                kind=action.kind_label,
                project_id=action.project_id,
                orch_id=action.orch_id,
                client_message_id=action.cid,
            ),
        )

    def deliver_remigrated(self, item: Remigrated, at: datetime) -> tuple[bool, bool, bool]:
        # A rehearsal never announces the migration warning, and it saves nothing.
        return (False, False, False)

    def retry_alerts(
        self, phase: AlertPhase, ctx: RetryContext, tel: Telemetry
    ) -> None:
        # A rehearsal retries nothing: the tick it announces is the one that would.
        return None

    def note(self, event: str, **fields: Any) -> None:
        self.tel.emit(event, **fields)


def _dequeue(ledger: Ledger, item: QueuedAlert) -> None:
    """Take this one alert out of the queue, leaving the rest in their order."""
    ledger.alerts.replace([alert for alert in ledger.alerts.entries() if alert is not item])
