"""The two outlets: the only place an external action actually happens.

`RealOutlet` runs the guarded `ao send` and saves the ledger; `DryOutlet` announces
the same action with `dry_run_*` and writes nothing. Everything else asks the outlet
it was given, so `dry_run` is decided once (plan §3.2, §5 #2).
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
from timbre.ledger import Ledger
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
