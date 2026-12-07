"""The event log has one shape, and `Telemetry.emit` is what builds it."""

from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)
import unittest

from timbre.store import Telemetry


def _at(second: int = 0) -> datetime:
    return datetime(2026, 11, 29, 12, 0, second, tzinfo=timezone.utc)


class TestTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        self.events: list[dict[str, object]] = []
        self.tel = Telemetry(self.events.append, now=lambda: _at(7))

    def test_emit_puts_ts_then_event_then_fields(self) -> None:
        self.tel.emit("sent", project_id="proj-a", kind="F1_worker_idle")
        self.assertEqual(
            self.events,
            [
                {
                    "ts": "2026-11-29T12:00:07Z",
                    "event": "sent",
                    "project_id": "proj-a",
                    "kind": "F1_worker_idle",
                }
            ],
        )
        self.assertEqual(list(self.events[0]), ["ts", "event", "project_id", "kind"])

    def test_emit_uses_the_stamp_the_caller_measured(self) -> None:
        self.tel.emit("read_gap", ts="2026-11-29T11:00:00Z", scope="item")
        self.assertEqual(self.events[0]["ts"], "2026-11-29T11:00:00Z")
        self.assertEqual(self.events[0]["event"], "read_gap")
        self.assertEqual(self.events[0]["scope"], "item")

    def test_emit_all_forwards_mappings_untouched(self) -> None:
        self.tel.emit_all(
            [
                {"ts": "2026-11-29T11:00:00Z", "event": "quota_wait_exit", "project_id": "p"},
                {"ts": "2026-11-29T11:00:01Z", "event": "cut_expired", "fact_key": "f7:p:s:t"},
            ]
        )
        self.assertEqual(
            [event["event"] for event in self.events],
            ["quota_wait_exit", "cut_expired"],
        )
        self.assertIsNot(self.events[0], self.events[1])


if __name__ == "__main__":
    unittest.main()
