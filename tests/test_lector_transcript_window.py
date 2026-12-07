"""The single AO -> Timbre transcript frontier: typed window, one date parse, uncapped reread.

These read through `read_foto` (and `_parse_window` where the parse count matters) so
they fail on the base commit, where the window is re-walked as raw JSON and
`TranscriptRead` still exists.
"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

from timbre.guard import CmdResult
from timbre.lector import ao_client, read_foto
from timbre.models import FotoOk, parse_utc_timestamp

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.lector_fixtures import FakeRunner, _ao_status_ready, _ao_version_ok, _ok  # noqa: E402


class TestTranscriptWindow(unittest.TestCase):
    def _base_responses(self, session_payload: dict[str, object]) -> dict[tuple[str, ...], CmdResult]:
        return {
            ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
            ("/bin/ao", "--version"): _ao_version_ok(),
            ("/bin/ao", "project", "ls", "--json"): _ok({"projects": [{"id": "proj-t"}]}),
            ("/bin/ao", "project", "get", "proj-t", "--json"): _ok(
                {"project": {"id": "proj-t", "repo": None}}
            ),
            ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                {"data": [session_payload]}
            ),
            ("/bin/ao", "review", "ls", "s-1", "--json"): _ok({"reviews": []}),
        }

    def _session(self) -> dict[str, object]:
        return {
            "id": "s-1",
            "projectId": "proj-t",
            "role": "worker",
            "status": "idle",
            "activity": "idle",
            "isTerminated": False,
            "lastActivityAt": "2026-11-23T10:18:17Z",
            "updatedAt": "2026-11-23T10:18:17Z",
            "prs": [],
        }

    def test_read_transcript_returns_the_enriched_session_and_transcript_read_is_gone(
        self,
    ) -> None:
        import timbre.transcripts as transcripts
        from timbre.models import SessionSnapshot

        payload = {
            "transcript": {
                "turns": [],
                "entries": [
                    {"sequence": 1, "createdAt": "2026-11-24T00:47:40Z", "kind": "activity"}
                ],
            }
        }

        class Stub:
            def read(self, template, args, **kwargs):
                return payload

            def shape_error(self, template, args, detail):
                raise AssertionError(detail)

        session = SessionSnapshot(
            id="s-1",
            project_id="proj-t",
            role="worker",
            status="working",
            activity="active",
            is_terminated=False,
            last_activity_at=parse_utc_timestamp("2026-11-24T00:00:00Z"),
            updated_at=parse_utc_timestamp("2026-11-24T00:00:00Z"),
            pr_numbers=(),
        )
        self.assertFalse(hasattr(transcripts, "TranscriptRead"))
        result = transcripts._read_transcript(Stub(), session)
        self.assertIsInstance(result, SessionSnapshot)
        assert isinstance(result, SessionSnapshot)
        self.assertIsNone(result.last_turn)
        self.assertIsNotNone(result.progress)

    def test_one_window_parses_each_entry_date_once_and_degrades_the_same(self) -> None:
        from unittest import mock

        import timbre.transcripts as transcripts

        entries: list[object] = []
        for index in range(59):
            entry: dict[str, object] = {
                "sequence": index if index % 4 else "7",
                "createdAt": "2026-11-24T00:47:40Z" if index % 3 else "not-a-date",
                "kind": "activity",
                "summary": f"paso {index}",
            }
            if index == 5:
                entry["sequence"] = 7.5
            if index == 6:
                entry["sequence"] = True
            entries.append(entry)
        entries.append("not-a-mapping")
        payload = {
            "transcript": {
                "turns": [
                    {"id": "turn-1", "state": "running", "startedAt": "2026-11-24T00:02:08Z"}
                ],
                "entries": entries,
                "hasMoreBefore": False,
            }
        }

        calls: list[str] = []
        real = transcripts.parse_utc_timestamp

        def counting(raw: str):
            calls.append(raw)
            return real(raw)

        with mock.patch.object(transcripts, "parse_utc_timestamp", counting):
            window = transcripts._parse_window(payload)
        self.assertEqual(len(window.entries), 59)
        # 59 entry dates and the window's one turn, each dated once at the frontier.
        self.assertEqual(len(calls), 60)
        self.assertTrue(window.entries_readable)
        self.assertTrue(window.oldest_first)
        self.assertIs(window.has_more_before, False)

        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = _ok(payload)
        outcome = read_foto(ao_client(FakeRunner(responses), "/bin/ao"))
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNone(session.progress)
        self.assertFalse(session.progress_readable)
        self.assertIsNotNone(session.open_turn)
        self.assertTrue(session.progress_covers_turn)

    def test_a_failed_uncapped_reread_keeps_the_capped_turn(self) -> None:
        full = (
            'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit '
            'reached for 5 hour. Your limit will reset at 2026-11-24 19:04:11","data":'
            '{"providerData":{"errorName":"provider.quota","service":"session"}}}'
        )
        truncated = full[:60] + "[... 146 chars omitted ...]" + full[-60:]
        capped = {
            "transcript": {
                "turns": [
                    {
                        "id": "turn-quota",
                        "state": "failed",
                        "requestedAt": "2026-11-24T07:21:51Z",
                        "completedAt": "2026-11-24T08:58:07Z",
                        "errorMessage": truncated,
                    }
                ],
                "entries": [
                    {"sequence": 1, "createdAt": "2026-11-24T08:58:07Z", "kind": "activity"}
                ],
            }
        }
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = _ok(capped)
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "0", "--json")
        ] = CmdResult(124, "", "command timed out after 10.0s")
        outcome = read_foto(ao_client(FakeRunner(responses), "/bin/ao"))
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNotNone(session.last_turn)
        assert session.last_turn is not None
        self.assertIn("[... 146 chars omitted ...]", session.last_turn.error or "")


if __name__ == "__main__":
    unittest.main()
