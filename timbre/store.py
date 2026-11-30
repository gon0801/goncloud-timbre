"""The event log: one telemetry call per event, so a name or a field cannot drift.

`events.jsonl` has always held `{"ts": ..., "event": ..., ...fields}`. `Telemetry`
is the only writer of that shape: `emit(name, **fields)` for an event this tick
builds, and `emit_all` for the ones a pure machine already returned as a mapping
(`quota.Event.to_dict`, `Baseline.advance`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from timbre.models import format_utc_timestamp


class Telemetry:
    """The tick's event sink.

    A caller that measured its moment at a different point of the tick passes
    `ts=`; everyone else gets the clock the tick was built with.
    """

    def __init__(
        self,
        sink: Callable[[dict[str, Any]], None],
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._sink = sink
        self._now = now if now is not None else (lambda: datetime.now(timezone.utc))

    def now(self) -> datetime:
        """The moment this tick was built with; a caller that measured another passes `ts=`."""
        return self._now()

    def emit(self, event: str, **fields: Any) -> None:
        stamp = fields.pop("ts", None)
        if stamp is None:
            stamp = format_utc_timestamp(self._now())
        self._sink({"ts": stamp, "event": event, **fields})

    def emit_all(self, events: Iterable[Mapping[str, Any]]) -> None:
        for event in events:
            self._sink(dict(event))
