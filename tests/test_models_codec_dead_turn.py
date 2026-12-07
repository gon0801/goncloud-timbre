"""The codec and the mark that let a build with F10 roll back safely.

A Foto saved before F10 has neither `last_turn_reply` nor `last_turn_asked_at`; it
loads with `unknown` and no alert. A reply value the type does not know is refused
with the field name. An F10 mark is opaque to a build without the rule, but its
`spoken_for` still answers the worker's F1.
"""

from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)
import unittest

from timbre.marks import (
    Mark,
    Marks,
)
from timbre.models import (
    Foto,
    SessionSnapshot,
)


def _at(hour: int = 11) -> datetime:
    return datetime(2026, 12, 5, hour, 0, tzinfo=timezone.utc)


SESSION = {
    "id": "sess-26",
    "project_id": "proj-9",
    "role": "worker",
    "status": "working",
    "activity": "idle",
    "is_terminated": False,
    "last_activity_at": "2026-12-05T11:16:21Z",
    "updated_at": "2026-12-05T11:17:27Z",
    "pr_numbers": [],
    "last_turn": {
        "id": "turn-1",
        "state": "failed",
        "started_at": "2026-12-05T11:16:15Z",
        "completed_at": "2026-12-05T11:17:27Z",
        "error": "internal",
    },
}

FOTO = {
    "schema_version": 1,
    "machine": "machine-pc",
    "ao_version": "0.15.8",
    "captured_at": "2026-12-05T11:19:27Z",
    "projects": [],
    "sessions": [SESSION],
    "reviews": [],
    "open_prs": [],
}


class TestTheSavedFotoWithoutTheReply(unittest.TestCase):
    def test_a_saved_foto_without_the_reply_loads_as_unknown(self) -> None:
        foto = Foto.from_dict(FOTO)
        session = foto.sessions[0]
        self.assertEqual(session.last_turn_reply, "unknown")
        self.assertIsNone(session.last_turn_asked_at)

    def test_the_reply_fields_survive_a_round_trip(self) -> None:
        session = SessionSnapshot.from_dict(
            {
                **SESSION,
                "last_turn_reply": "unanswered",
                "last_turn_asked_at": "2026-12-05T11:16:15Z",
            }
        )
        self.assertEqual(session.last_turn_reply, "unanswered")
        self.assertEqual(
            SessionSnapshot.from_dict(session.to_dict()).last_turn_reply, "unanswered"
        )

    def test_an_unknown_reply_value_is_refused_by_name(self) -> None:
        with self.assertRaises(ValueError) as caught:
            SessionSnapshot.from_dict({**SESSION, "last_turn_reply": "maybe"})
        self.assertEqual(
            str(caught.exception), "field 'last_turn_reply' has unexpected value 'maybe'"
        )


class TestTheMarksOfARollback(unittest.TestCase):
    def test_the_marks_of_a_rollback_answer_the_f1(self) -> None:
        f10_key = "f10:proj-9:sess-26:turn-1"
        f1_key = "f1:proj-9:sess-26:2026-12-05T11:17:27Z"
        marks = Marks(
            {f10_key: Mark(status="sent", updated_at=_at(), spoken_for=(f1_key,))}
        )
        self.assertTrue(marks.delivered(f1_key))
        self.assertFalse(marks.delivered("f1:proj-9:sess-26:2026-12-05T11:00:00Z"))


if __name__ == "__main__":
    unittest.main()
