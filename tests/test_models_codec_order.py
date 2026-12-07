"""The load order the state had before the codec: early shape checks, then records.

The old decoders checked every optional field and every collection before decoding a
nested record, and decoded the records in the dataclass's own argument order. Two
malformed fields at once therefore landed on the earlier check. These cases keep that
order, which is what a saved Foto with more than one bad field relied on.
"""

from __future__ import annotations

import unittest

from timbre.models import (
    Foto,
    Hecho,
    ReadGap,
    SessionSnapshot,
    TurnSnapshot,
)

FOTO = {
    "schema_version": 1,
    "machine": "m",
    "ao_version": "a",
    "captured_at": "2026-11-20T12:00:00Z",
    "projects": [],
    "sessions": [],
    "reviews": [],
    "open_prs": [],
}
SESSION = {
    "id": "sess-1",
    "project_id": "proj-1",
    "role": "worker",
    "status": "running",
    "activity": "active",
    "is_terminated": False,
    "last_activity_at": "2026-11-20T12:00:00Z",
    "updated_at": "2026-11-20T12:00:00Z",
    "pr_numbers": [1],
}
TURN = {
    "id": "turn-1",
    "state": "completed",
    "started_at": "2026-11-20T12:00:00Z",
    "completed_at": None,
    "error": None,
}
HECHO = {
    "kind": "F1_worker_idle",
    "project_id": "proj-1",
    "target": "orchestrator",
    "orchestrator_id": None,
    "fact_key": "k",
    "detected_at": "2026-11-20T12:00:00Z",
    "summary": "s",
}
GAP = {
    "scope": "project",
    "command": "c",
    "fault": "f",
    "detail": "d",
    "project_ids": [],
    "session_id": None,
}


class TestTheEarlyShapePassKeepsTheOldOrder(unittest.TestCase):
    def assert_rejects(self, message: str, call: object) -> None:
        with self.assertRaises(ValueError) as caught:
            call()  # type: ignore[operator]
        self.assertEqual(str(caught.exception), message)

    def test_a_later_collection_is_rejected_before_an_earlier_nested_record(self) -> None:
        payload = {**FOTO, "projects": [None], "sessions": None}
        self.assert_rejects(
            "field 'sessions' must be a list",
            lambda: Foto.from_dict(payload),
        )

    def test_a_required_scalar_comes_after_the_early_collection(self) -> None:
        payload = {**SESSION, "pr_numbers": None, "id": None}
        self.assert_rejects(
            "field 'pr_numbers' must be a list of ints",
            lambda: SessionSnapshot.from_dict(payload),
        )

    def test_a_required_scalar_comes_after_an_optional_string(self) -> None:
        payload = {**HECHO, "orchestrator_id": 3, "kind": "zzz"}
        self.assert_rejects(
            "field 'orchestrator_id' must be str or None",
            lambda: Hecho.from_dict(payload),
        )

    def test_a_required_scalar_comes_after_an_optional_timestamp(self) -> None:
        payload = {**TURN, "completed_at": 3, "id": None}
        self.assert_rejects(
            "field 'completed_at' must be str or None",
            lambda: TurnSnapshot.from_dict(payload),
        )

    def test_a_required_scalar_comes_after_a_gap_collection(self) -> None:
        payload = {**GAP, "project_ids": [3], "scope": "zzz"}
        self.assert_rejects(
            "field 'project_ids' must be a list of strings",
            lambda: ReadGap.from_dict(payload),
        )

    def test_a_nested_record_is_decoded_after_the_required_scalars(self) -> None:
        payload = {**SESSION, "last_turn": {**TURN, "state": "zzz"}, "id": None}
        self.assert_rejects(
            "field 'id' must be str",
            lambda: SessionSnapshot.from_dict(payload),
        )

    def test_a_nested_record_is_decoded_after_a_bad_scalar_in_foto(self) -> None:
        payload = {**FOTO, "schema_version": "1", "projects": [{}]}
        self.assert_rejects(
            "field 'schema_version' must be int",
            lambda: Foto.from_dict(payload),
        )


if __name__ == "__main__":
    unittest.main()
