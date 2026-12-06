"""Codec and ledger serialization tests for `ClosureSignal` and sticky `F11_project_closed`."""

from __future__ import annotations

from datetime import datetime
import json
import unittest

from timbre.ledger import Ledger
from timbre.models import (
    SCHEMA_VERSION,
    Foto,
    ProjectInfo,
    SessionSnapshot,
    parse_utc_timestamp,
)


def _ts(raw: str) -> datetime:
    return parse_utc_timestamp(raw)


def _base_foto_dict() -> dict:
    foto = Foto(
        schema_version=SCHEMA_VERSION,
        machine="machine-mac",
        ao_version="0.15.9",
        captured_at=_ts("2026-12-06T10:03:00Z"),
        projects=(ProjectInfo(id="proj-10", github_repo="owner/repo-1"),),
        sessions=(
            SessionSnapshot(
                id="sess-1",
                project_id="proj-10",
                role="orchestrator",
                status="working",
                activity="idle",
                is_terminated=False,
                last_activity_at=_ts("2026-12-06T10:02:46Z"),
                updated_at=_ts("2026-12-06T10:02:46Z"),
                pr_numbers=(),
            ),
        ),
        reviews=(),
        open_prs=(),
    )
    return json.loads(json.dumps(foto.to_dict()))


class TestClosureCodecAndLedger(unittest.TestCase):
    def test_a_saved_foto_without_closure_loads_as_none(self) -> None:
        raw = _base_foto_dict()
        raw["sessions"][0].pop("closure", None)
        loaded = Foto.from_dict(raw)
        self.assertIsNone(loaded.sessions[0].closure)

    def test_closure_round_trips_in_foto(self) -> None:
        from timbre.models import ClosureSignal

        raw = _base_foto_dict()
        raw["sessions"][0]["closure"] = {
            "id": "id-4",
            "kind": "closed",
            "declared_at": "2026-12-06T10:02:21Z",
            "summary": "18 PRs integrados en main.",
        }
        loaded = Foto.from_dict(raw)
        self.assertEqual(
            loaded.sessions[0].closure,
            ClosureSignal(
                id="id-4",
                kind="closed",
                declared_at=_ts("2026-12-06T10:02:21Z"),
                summary="18 PRs integrados en main.",
            ),
        )
        self.assertEqual(Foto.from_dict(json.loads(json.dumps(loaded.to_dict()))), loaded)

    def test_an_invalid_closure_kind_is_refused_by_name(self) -> None:
        raw = _base_foto_dict()
        raw["sessions"][0]["closure"] = {
            "id": "id-4",
            "kind": "paused",
            "declared_at": "2026-12-06T10:02:21Z",
            "summary": "algo",
        }
        with self.assertRaises(ValueError) as ctx:
            Foto.from_dict(raw)
        self.assertIn("kind", str(ctx.exception))

    def test_state_with_sticky_f11_mark_round_trips_cleanly(self) -> None:
        payload = {
            "version": 2,
            "sent_keys": {
                "f11:proj-10:sess-1:id-4": {
                    "status": "sent",
                    "updated_at": "2026-12-06T10:03:00Z",
                    "target": "david",
                    "kind": "F11_project_closed",
                    "sticky": True,
                }
            },
            "pending_david_alerts": [
                {
                    "fact_key": "f11:proj-10:sess-1:id-5",
                    "text": "Timbre en MacBook Pro, proyecto proj-10.\nEncargo cerrado.\nResumen: Listo.",
                    "queued_at": "2026-12-06T10:05:00Z",
                    "kind": "F11_project_closed",
                    "project_id": "proj-10",
                }
            ],
        }
        ledger = Ledger.from_dict(payload)
        mark = ledger.marks.get("f11:proj-10:sess-1:id-4")
        self.assertIsNotNone(mark)
        assert mark is not None
        self.assertTrue(mark.sticky)
        self.assertEqual(mark.kind, "F11_project_closed")
        queued = ledger.alerts.entries()[0]
        self.assertTrue(queued.sticky)
        dumped = ledger.to_dict()
        self.assertIs(dumped["sent_keys"]["f11:proj-10:sess-1:id-4"]["sticky"], True)
        ledger.prune(_ts("2026-12-20T10:03:00Z"))
        self.assertTrue(ledger.marks.delivered("f11:proj-10:sess-1:id-4"))


if __name__ == "__main__":
    unittest.main()
