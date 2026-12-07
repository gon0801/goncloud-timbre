"""The dead-turn reading: whether the last finished turn left its own reply.

`read_foto` is the only public entry: every case builds the real `ao session get`
payload, runs the read, and asserts the typed `last_turn_reply` and the hour it was
last asked. The 2026-12-05 fixture is the real window of a worker that reasoned once
and then died; its activities are not replies.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

from timbre.guard import CmdResult
from timbre.lector import ao_client, read_foto
from timbre.models import FotoOk, format_utc_timestamp

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.lector_fixtures import FakeRunner, _ao_status_ready, _ao_version_ok, _ok  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ao_0158_session_get_60_dead_turn.json"


def _session_item(session_id: str, project_id: str) -> dict[str, object]:
    return {
        "id": session_id,
        "projectId": project_id,
        "role": "worker",
        "status": "working",
        "activity": "idle",
        "isTerminated": False,
        "lastActivityAt": "2026-12-05T11:16:21Z",
        "updatedAt": "2026-12-05T11:17:27Z",
        "prs": [],
    }


def _completed_turn(turn_id: str = "turn-1") -> dict[str, object]:
    return {
        "id": turn_id,
        "state": "completed",
        "requestedAt": "2026-12-05T11:16:15Z",
        "startedAt": "2026-12-05T11:16:15Z",
        "completedAt": "2026-12-05T11:17:27Z",
    }


def _payload(turns: list[dict[str, object]], entries: object) -> dict[str, object]:
    return {"transcript": {"order": "oldest_first", "turns": turns, "entries": entries}}


class TestTheDeadTurnReading(unittest.TestCase):
    def _responses(
        self,
        payload: dict[str, object],
        *,
        wide: dict[str, object] | None = None,
    ) -> dict[tuple[str, ...], CmdResult]:
        responses: dict[tuple[str, ...], CmdResult] = {
            ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
            ("/bin/ao", "--version"): _ao_version_ok(),
            ("/bin/ao", "project", "ls", "--json"): _ok({"projects": [{"id": "proj-9"}]}),
            ("/bin/ao", "project", "get", "proj-9", "--json"): _ok(
                {"project": {"id": "proj-9", "repo": None}}
            ),
            ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                {"data": [_session_item("sess-26", "proj-9")]}
            ),
            ("/bin/ao", "review", "ls", "sess-26", "--json"): _ok({"reviews": []}),
            (
                "/bin/ao", "session", "get", "sess-26", "--transcript", "60", "--cap", "400", "--json"
            ): _ok(payload),
        }
        if wide is not None:
            responses[
                (
                    "/bin/ao", "session", "get", "sess-26", "--transcript", "120",
                    "--cap", "400", "--json",
                )
            ] = _ok(wide)
        return responses

    def _read(self, payload: dict[str, object], *, wide: dict[str, object] | None = None):
        outcome = read_foto(
            ao_client(FakeRunner(self._responses(payload, wide=wide)), "/bin/ao"),
        )
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        return outcome.foto.sessions[0]

    def test_the_real_window_reads_the_failed_turn_and_its_missing_reply(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        session = self._read(payload)
        self.assertEqual(session.last_turn_reply, "unanswered")
        self.assertEqual(
            format_utc_timestamp(session.last_turn_asked_at),
            "2026-12-05T11:16:15Z",
        )
        assert session.last_turn is not None
        self.assertEqual(session.last_turn.state, "failed")

    def test_a_turn_whose_prompt_is_not_in_the_window_stays_unknown(self) -> None:
        session = self._read(
            _payload(
                [_completed_turn()],
                [{"turnId": "turn-1", "createdAt": "2026-12-05T11:16:21Z", "kind": "activity"}],
            )
        )
        self.assertEqual(session.last_turn_reply, "unknown")
        self.assertIsNone(session.last_turn_asked_at)

    def test_an_entry_of_the_turn_without_a_date_stays_unknown(self) -> None:
        session = self._read(
            _payload(
                [_completed_turn()],
                [{"turnId": "turn-1", "createdAt": "ayer", "role": "user"}],
            )
        )
        self.assertEqual(session.last_turn_reply, "unknown")
        self.assertIsNone(session.last_turn_asked_at)

    def test_a_reply_after_a_later_prompt_is_answered(self) -> None:
        session = self._read(
            _payload(
                [_completed_turn()],
                [
                    {"turnId": "turn-1", "createdAt": "2026-12-05T11:16:15Z", "role": "user"},
                    {"turnId": "turn-1", "createdAt": "2026-12-05T11:16:20Z", "role": "assistant"},
                    {"turnId": "turn-1", "createdAt": "2026-12-05T11:16:25Z", "role": "user"},
                    {"turnId": "turn-1", "createdAt": "2026-12-05T11:16:30Z", "role": "assistant"},
                ],
            )
        )
        self.assertEqual(session.last_turn_reply, "answered")
        self.assertEqual(
            format_utc_timestamp(session.last_turn_asked_at), "2026-12-05T11:16:25Z"
        )

    def test_a_prompt_after_the_reply_is_unanswered(self) -> None:
        session = self._read(
            _payload(
                [_completed_turn()],
                [
                    {"turnId": "turn-1", "createdAt": "2026-12-05T11:16:15Z", "role": "user"},
                    {"turnId": "turn-1", "createdAt": "2026-12-05T11:16:20Z", "role": "assistant"},
                    {"turnId": "turn-1", "createdAt": "2026-12-05T11:16:25Z", "role": "user"},
                ],
            )
        )
        self.assertEqual(session.last_turn_reply, "unanswered")
        self.assertEqual(
            format_utc_timestamp(session.last_turn_asked_at), "2026-12-05T11:16:25Z"
        )

    def test_activities_that_are_not_messages_do_not_count_as_a_reply(self) -> None:
        session = self._read(
            _payload(
                [_completed_turn()],
                [
                    {"turnId": "turn-1", "createdAt": "2026-12-05T11:16:15Z", "role": "user"},
                    {
                        "turnId": "turn-1",
                        "createdAt": "2026-12-05T11:16:21Z",
                        "kind": "activity",
                        "activityKind": "reasoning",
                    },
                ],
            )
        )
        self.assertEqual(session.last_turn_reply, "unanswered")

    def test_the_reply_is_read_from_the_widest_window(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        session = self._read({"transcript": {"entries": []}}, wide=payload)
        self.assertEqual(session.last_turn_reply, "unanswered")
        self.assertEqual(
            format_utc_timestamp(session.last_turn_asked_at), "2026-12-05T11:16:15Z"
        )

    def test_a_missing_entries_list_stays_unknown(self) -> None:
        session = self._read(
            {"transcript": {"order": "oldest_first", "turns": [_completed_turn()]}}
        )
        self.assertEqual(session.last_turn_reply, "unknown")
        self.assertIsNone(session.last_turn_asked_at)


if __name__ == "__main__":
    unittest.main()
