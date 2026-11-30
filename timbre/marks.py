"""The delivery marks of the ledger: one typed `Mark` per `fact_key`.

`Marks` is the only writer of the `sent_keys` map; `Mark.to_dict` keeps the v2 shape
and writes no empty option, so a quiet state stays byte for byte what v1 wrote.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from timbre import keys
from timbre.baseline import F1Anchor, _int_or_zero, _parse_optional
from timbre.models import format_utc_timestamp

SENT_KEY_TTL_DAYS = 7

# Fields a v2 mark knows. Anything else a file carries (`nota` on Gon-PC) travels
# back in `Mark.extra` and is written unchanged.
_MARK_FIELDS = frozenset(
    {
        "status",
        "updated_at",
        "target",
        "kind",
        "client_message_id",
        "orch_id",
        "covered",
        "spoken_for",
        "recover_failures",
        "sticky",
        "anchor",
    }
)


def _entry_timestamp(mark: Mark) -> datetime | None:
    """The date v1 pruned by: `updated_at`, then `sent_at`, then `created_at`."""
    if mark.updated_at is not None:
        return mark.updated_at
    for name in ("sent_at", "created_at"):
        parsed = _parse_optional(mark.extra.get(name))
        if parsed is not None:
            return parsed
    return None


def _spoken_spells(mark: Mark) -> dict[str, str]:
    """The `covered_idle` map a mark's `spoken_for` stands for, as v1 wrote it."""
    spells: dict[str, str] = {}
    for fact_key in mark.spoken_for:
        parsed = keys.parse_f1(fact_key)
        if parsed is not None:
            _, session_id, spell = parsed
            spells[session_id] = spell
    return spells


@dataclass
class Mark:
    """One delivered fact (before `sent_keys[key]`)."""

    status: str | None = None
    updated_at: datetime | None = None
    target: str | None = None
    kind: str | None = None
    client_message_id: str | None = None
    orch_id: str | None = None
    covered: tuple[str, ...] = ()
    spoken_for: tuple[str, ...] = ()
    recover_failures: int = 0
    sticky: bool = False
    anchor: F1Anchor | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """The v2 shape: an option that is empty is not written at all."""
        payload: dict[str, Any] = {}
        if self.status is not None:
            payload["status"] = self.status
        if self.updated_at is not None:
            payload["updated_at"] = format_utc_timestamp(self.updated_at)
        if self.target is not None:
            payload["target"] = self.target
        if self.kind is not None:
            payload["kind"] = self.kind
        if self.client_message_id is not None:
            payload["client_message_id"] = self.client_message_id
        if self.orch_id is not None:
            payload["orch_id"] = self.orch_id
        if self.covered:
            payload["covered"] = list(self.covered)
        if self.spoken_for:
            payload["spoken_for"] = list(self.spoken_for)
        if self.recover_failures:
            payload["recover_failures"] = self.recover_failures
        if self.sticky:
            payload["sticky"] = True
        if self.anchor is not None:
            payload["anchor"] = self.anchor.to_dict()
        for key, value in self.extra.items():
            payload.setdefault(key, value)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Mark:
        covered_raw = data.get("covered")
        covered = (
            tuple(item for item in covered_raw if isinstance(item, str))
            if isinstance(covered_raw, list)
            else ()
        )
        spoken_raw = data.get("spoken_for")
        spoken = (
            tuple(item for item in spoken_raw if isinstance(item, str))
            if isinstance(spoken_raw, list)
            else ()
        )
        anchor_raw = data.get("anchor")
        anchor = (
            F1Anchor.from_dict(anchor_raw) if isinstance(anchor_raw, Mapping) else None
        )
        extra = {
            key: value
            for key, value in data.items()
            # `covered_idle` is the v1 compatibility mirror of `spoken_for` that a v2
            # file also carries until PR11 (see `Ledger.to_dict`): it is derived on
            # every write, never read back as if it were a field of its own.
            if key not in _MARK_FIELDS and key != "covered_idle"
        }
        return cls(
            status=data.get("status") if isinstance(data.get("status"), str) else None,
            updated_at=_parse_optional(data.get("updated_at")),
            target=data.get("target") if isinstance(data.get("target"), str) else None,
            kind=data.get("kind") if isinstance(data.get("kind"), str) else None,
            client_message_id=(
                data.get("client_message_id")
                if isinstance(data.get("client_message_id"), str)
                else None
            ),
            orch_id=data.get("orch_id") if isinstance(data.get("orch_id"), str) else None,
            covered=covered,
            spoken_for=spoken,
            recover_failures=_int_or_zero(data.get("recover_failures")),
            sticky=data.get("sticky") is True,
            anchor=anchor,
            extra=extra,
        )


class Marks:
    """The only writer of `sent_keys`."""

    def __init__(self, marks: Mapping[str, Mark] | None = None) -> None:
        self._marks: dict[str, Mark] = dict(marks or {})

    def __len__(self) -> int:
        return len(self._marks)

    def __contains__(self, key: object) -> bool:
        return key in self._marks

    def keys(self) -> tuple[str, ...]:
        return tuple(self._marks)

    def items(self) -> tuple[tuple[str, Mark], ...]:
        return tuple(self._marks.items())

    def get(self, key: str) -> Mark | None:
        return self._marks.get(key)

    def status(self, key: str) -> str | None:
        mark = self._marks.get(key)
        return mark.status if mark is not None else None

    def delivered(self, key: str) -> bool:
        """True if this key was sent, directly or as the F1 a delivered cut spoke for."""
        mark = self._marks.get(key)
        if mark is not None and mark.extra.get("legacy_covered_idle"):
            # The v1 top-level `covered_idle` said this spell was already covered,
            # even when its own mark was still pending_send.
            return True
        if mark is not None and mark.status == "sent":
            return True
        return any(
            other.status == "sent" and key in other.spoken_for
            for other in self._marks.values()
        )

    def recovery_cid(self, key: str) -> str | None:
        mark = self._marks.get(key)
        if mark is None or mark.status != "pending_send":
            return None
        return mark.client_message_id

    def covered(self, key: str, fallback: tuple[str, ...]) -> tuple[str, ...]:
        mark = self._marks.get(key)
        return mark.covered if mark is not None and mark.covered else fallback

    def covered_spell(self, key: str) -> dict[str, str]:
        mark = self._marks.get(key)
        if mark is None:
            return {}
        spell: dict[str, str] = {}
        for fact_key in mark.spoken_for:
            parsed = keys.parse_f1(fact_key)
            if parsed is not None:
                _, session_id, idle_at = parsed
                spell[session_id] = idle_at
        return spell

    def sticky(self, key: str) -> bool:
        mark = self._marks.get(key)
        return mark is not None and mark.sticky

    def begin(
        self,
        keys_: tuple[str, ...],
        *,
        cid: str,
        orch_id: str,
        at: datetime,
        covered: tuple[str, ...],
        spoken_for: tuple[str, ...],
        anchors: Mapping[str, F1Anchor],
    ) -> None:
        for key in keys_:
            self._marks[key] = Mark(
                status="pending_send",
                updated_at=at,
                client_message_id=cid,
                orch_id=orch_id,
                covered=covered,
                spoken_for=spoken_for,
                anchor=anchors.get(key),
            )

    def confirm(self, keys_: tuple[str, ...], *, cid: str, orch_id: str, at: datetime) -> None:
        for key in keys_:
            prior = self._marks.get(key)
            self._marks[key] = Mark(
                status="sent",
                updated_at=at,
                client_message_id=cid,
                orch_id=orch_id,
                spoken_for=prior.spoken_for if prior is not None else (),
                sticky=prior.sticky if prior is not None else False,
                anchor=prior.anchor if prior is not None else None,
            )

    def record_david(self, key: str, *, kind: str, at: datetime, sticky: bool = False) -> None:
        self._marks[key] = Mark(
            status="sent",
            updated_at=at,
            target="david",
            kind=kind,
            sticky=sticky,
        )

    def bump_recover_failures(self, keys_: tuple[str, ...]) -> int:
        current = max(
            (self._marks[key].recover_failures for key in keys_ if key in self._marks),
            default=0,
        )
        failures = current + 1
        for key in keys_:
            mark = self._marks.get(key)
            if mark is not None:
                mark.recover_failures = failures
        return failures

    def forget(self, keys_: tuple[str, ...]) -> None:
        for key in keys_:
            self._marks.pop(key, None)

    def prune(self, now: datetime) -> None:
        cutoff = now.astimezone(timezone.utc) - timedelta(days=SENT_KEY_TTL_DAYS)
        self._marks = {
            key: mark
            for key, mark in self._marks.items()
            if (stamp := _entry_timestamp(mark)) is None or stamp >= cutoff
        }

    def to_dict(self) -> dict[str, Any]:
        return {key: mark.to_dict() for key, mark in self._marks.items()}
