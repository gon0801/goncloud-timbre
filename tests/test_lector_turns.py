"""Turn and progress reading: undated entries, unknown states and the retry window."""

from __future__ import annotations

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from timbre.cli import EXIT_CLI_CONTRACT_ERROR, EXIT_DAEMON_OFFLINE, EXIT_OK, main
from timbre.detector import detect
from timbre.ledger import Baseline
from timbre.lector import (
    MACOS_AO_FALLBACK,
    parse_github_repo,
    parse_utc_timestamp,
    read_foto,
    resolve_ao_binary,
    resolve_gh_binary,
)
from timbre.guard import CmdResult
from timbre.prs import reduce_ci_rollup
from timbre.models import (
    SCHEMA_VERSION,
    CliContractError,
    DaemonOffline,
    Foto,
    FotoOk,
    GapScope,
    ReadGap,
    format_utc_timestamp,
)
from timbre.quota import classify_provider_stop

import sys

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.lector_fixtures import *  # noqa: E402,F401,F403


class TestTurnReading(unittest.TestCase):
    FIXTURES = Path(__file__).resolve().parent / "fixtures"

    def _fixture(self, name: str) -> str:
        return (self.FIXTURES / name).read_text(encoding="utf-8")

    def _base_responses(self, session_payload: dict[str, object]) -> dict[tuple[str, ...], CmdResult]:
        return {
            ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
            ("/bin/ao", "--version"): _ao_version_ok(),
            ("/bin/ao", "project", "ls", "--json"): _ok(
                {"projects": [{"id": "proj-t"}]}
            ),
            ("/bin/ao", "project", "get", "proj-t", "--json"): _ok(
                {"project": {"id": "proj-t", "repo": None}}
            ),
            (
                "/bin/ao",
                "session",
                "ls",
                "-a",
                "--include-terminated",
                "--json",
            ): _ok({"data": [session_payload]}),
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

    def test_idle_live_session_carries_its_last_finished_turn(self) -> None:
        outcome = read_foto(
            runner=FakeRunner(self._base_responses(self._session())),
            ao_bin="/bin/ao",
        )
        self.assertIsInstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNotNone(session.last_turn)
        assert session.last_turn is not None
        self.assertEqual(session.last_turn.state, "completed")
        self.assertEqual(
            session.last_turn.started_at, parse_utc_timestamp("2026-11-23T10:18:17Z")
        )
        self.assertIsNone(session.last_turn.error)

    def _assert_one_project_gap(
        self, outcome: object, *, command: str, fault: str, detail: str, session_id: str | None
    ) -> None:
        """PR2 (B1): what used to abort the read is a PROJECT gap on proj-t; the session stays."""
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(
            outcome.foto.gaps,
            (ReadGap(scope=GapScope.PROJECT, command=command, fault=fault, detail=detail,
                     project_ids=("proj-t",), session_id=session_id),),
        )

    def test_malformed_turn_payload_leaves_a_gap_on_its_project(self) -> None:
        # Rewritten in PR2 (B1): this pinned the whole read aborting.
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(returncode=0, stdout='{"transcript": {"turns": "nope"}}', stderr="")
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self._assert_one_project_gap(
            outcome,
            command="ao session get <session> --transcript 60 --cap 400 --json",
            fault="contract",
            detail="field 'turns' must be a list",
            session_id="s-1",
        )
        assert isinstance(outcome, FotoOk)
        self.assertEqual([s.id for s in outcome.foto.sessions], ["s-1"])
        self.assertIsNone(outcome.foto.sessions[0].last_turn)

    def test_a_truncated_quota_error_is_read_again_without_cap(self) -> None:
        full = (
            'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit '
            'reached for 5 hour. Your limit will reset at 2026-11-24 19:04:11","data":'
            '{"providerData":{"errorName":"provider.quota","service":"session"}}}'
        )
        truncated = full[:60] + "[... 146 chars omitted ...]" + full[-60:]

        def payload(error: str) -> dict[str, object]:
            return {
                "transcript": {
                    "turns": [
                        {
                            "id": "turn-quota",
                            "state": "failed",
                            "requestedAt": "2026-11-24T07:21:51Z",
                            "completedAt": "2026-11-24T08:58:07Z",
                            "errorMessage": error,
                        }
                    ],
                    "entries": [
                        {
                            "sequence": 1,
                            "createdAt": "2026-11-24T08:58:07Z",
                            "kind": "activity",
                        }
                    ],
                }
            }

        # The elided text is the one that hid the reset hour from the classifier.
        self.assertIsNone(classify_provider_stop(truncated).resume_at)

        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = _ok(payload(truncated))
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "0", "--json")
        ] = _ok(payload(full))
        runner = FakeRunner(responses)
        outcome = read_foto(runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNotNone(session.last_turn)
        assert session.last_turn is not None
        self.assertIn("reset at 2026-11-24 19:04:11", session.last_turn.error or "")
        self.assertEqual(
            format_utc_timestamp(
                classify_provider_stop(
                    session.last_turn.error, failed_at=session.last_turn.completed_at
                ).resume_at
            ),
            "2026-11-24T11:06:11Z",
        )
        self.assertIn(
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "0", "--json"),
            runner.calls,
        )

    def test_waiting_input_and_unknown_activities_are_tolerated(self) -> None:
        cases = (
            ("waiting_input", "waiting_input", None),
            ("paused", "unknown", "paused"),
        )
        for activity, expected, detail in cases:
            with self.subTest(activity=activity):
                outcome = read_foto(
                    runner=FakeRunner(
                        self._base_responses({**self._session(), "activity": activity})
                    ),
                    ao_bin="/bin/ao",
                )
                self.assertIsInstance(outcome, FotoOk)
                session = outcome.foto.sessions[0]
                self.assertEqual(session.activity, expected)
                self.assertEqual(session.activity_detail, detail)

    def test_unknown_turn_state_is_skipped_not_fatal(self) -> None:
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "t-1",
                                "state": "interrupted",
                                "requestedAt": "2026-11-23T10:18:17Z",
                            },
                            {
                                "id": "t-2",
                                "state": "completed",
                                "requestedAt": "2026-11-23T10:19:17Z",
                                "completedAt": "2026-11-23T10:19:17Z",
                            },
                        ]
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNotNone(session.last_turn)
        assert session.last_turn is not None
        self.assertEqual(session.last_turn.id, "t-2")

    def test_only_unknown_turn_states_leave_the_turn_unknown(self) -> None:
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "t-1",
                                "state": "interrupted",
                                "requestedAt": "2026-11-23T10:18:17Z",
                            }
                        ]
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        self.assertIsNone(outcome.foto.sessions[0].last_turn)

    def test_newer_unknown_turn_hides_an_older_failed_turn(self) -> None:
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "t-failed",
                                "state": "failed",
                                "requestedAt": "2026-11-23T10:18:17Z",
                                "completedAt": "2026-11-23T10:18:18Z",
                                "errorMessage": "Usage limit reached",
                            },
                            {
                                "id": "t-interrupted",
                                "state": "interrupted",
                                "requestedAt": "2026-11-23T10:20:17Z",
                            },
                        ]
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        self.assertIsNone(outcome.foto.sessions[0].last_turn)

    def test_contract_error_keeps_known_session_and_project(self) -> None:
        # Rewritten in PR2: an `activity` that is not text now degrades to "unknown"
        # (AGENTS invariant), and a field that is still unreadable names the project
        # and session in its gap instead of in an abort.
        odd_activity = {**self._session(), "activity": 123}
        outcome = read_foto(
            runner=FakeRunner(self._base_responses(odd_activity)), ao_bin="/bin/ao"
        )
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(outcome.foto.gaps, ())
        self.assertEqual(
            [(s.id, s.activity, s.activity_detail) for s in outcome.foto.sessions],
            [("s-1", "unknown", None)],
        )

        bad_date = {**self._session(), "updatedAt": "yesterday"}
        outcome = read_foto(runner=FakeRunner(self._base_responses(bad_date)), ao_bin="/bin/ao")
        self._assert_one_project_gap(
            outcome,
            command="ao session ls -a --include-terminated --json",
            fault="contract",
            detail="invalid 'updatedAt': invalid RFC3339 timestamp: 'yesterday'",
            session_id="s-1",
        )

    def test_unknown_turn_without_a_date_makes_the_turn_unknown(self) -> None:
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "t-failed",
                                "state": "failed",
                                "requestedAt": "2026-11-23T10:18:17Z",
                                "completedAt": "2026-11-23T10:18:18Z",
                                "errorMessage": "Usage limit reached",
                            },
                            {"id": "t-interrupted", "state": "interrupted"},
                        ]
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        self.assertIsNone(outcome.foto.sessions[0].last_turn)

    def test_project_get_error_keeps_known_project(self) -> None:
        responses = self._base_responses(self._session())
        responses[("/bin/ao", "project", "get", "proj-t", "--json")] = CmdResult(
            returncode=1, stdout="", stderr="project lookup failed"
        )
        runner = FakeRunner(responses)
        outcome = read_foto(runner=runner, ao_bin="/bin/ao")
        self._assert_one_project_gap(
            outcome,
            command="ao project get <project> --json",
            fault="contract",
            detail="project lookup failed",
            session_id=None,
        )
        assert isinstance(outcome, FotoOk)
        self.assertEqual(outcome.foto.projects[0].id, "proj-t")
        # The project is not processed this tick, so its sessions are not read.
        self.assertEqual([call[1:3] for call in runner.calls if call[1] in ("session", "review")],
                         [("session", "ls")])

    def test_project_get_invalid_repo_keeps_known_project(self) -> None:
        responses = self._base_responses(self._session())
        responses[("/bin/ao", "project", "get", "proj-t", "--json")] = _ok(
            {"project": {"id": "proj-t", "repo": 123}}
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self._assert_one_project_gap(
            outcome,
            command="ao project get <project> --json",
            fault="contract",
            detail="project object 'repo' must be string or null",
            session_id=None,
        )

    def test_session_without_transcript_keeps_turn_unknown(self) -> None:
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(returncode=1, stdout="", stderr="this session has no durable transcript")
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        self.assertIsNone(outcome.foto.sessions[0].last_turn)

    def test_cli_drift_on_session_get_fails_closed(self) -> None:
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(returncode=2, stdout="", stderr="unknown option '--cap'")
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self._assert_one_project_gap(
            outcome,
            command="ao session get <session> --transcript 60 --cap 400 --json",
            fault="contract",
            detail="unknown option '--cap'",
            session_id="s-1",
        )

    def test_active_session_reports_progress_and_its_open_turn(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=self._fixture("ao_0153_session_get_20_hung_turn.json"),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertEqual(session.activity, "active")
        self.assertIsNotNone(session.open_turn)
        assert session.open_turn is not None
        self.assertEqual(session.open_turn.state, "running")
        self.assertIsNone(session.open_turn.completed_at)
        self.assertIsNone(session.last_turn)
        self.assertIsNotNone(session.progress)
        assert session.progress is not None
        self.assertEqual(
            format_utc_timestamp(session.progress.last_entry_at), "2026-11-24T00:47:40Z"
        )
        self.assertEqual(session.progress.last_step, "command: (redacted)")
        self.assertEqual(session.progress.turn_id, session.open_turn.id)

    def test_progress_survives_a_window_without_turns(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        payload = json.loads(self._fixture("ao_0153_session_get_20_no_turns.json"))
        response = CmdResult(returncode=0, stdout=json.dumps(payload), stderr="")
        for window in ("60", "120"):
            responses[
                ("/bin/ao", "session", "get", "s-1", "--transcript", window, "--cap", "400", "--json")
            ] = response
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNone(session.last_turn)
        self.assertIsNotNone(session.progress, "entries must still date the session")
        assert session.progress is not None
        self.assertEqual(
            format_utc_timestamp(session.progress.last_entry_at),
            "2026-11-23T18:18:07Z",
        )

    def test_a_queued_successor_does_not_shift_the_open_turn(self) -> None:
        # The real shape at 00:57:40Z: turn 1 running, turn 2 requested but queued.
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "turn-1",
                                "state": "running",
                                "requestedAt": "2026-11-24T00:02:00Z",
                                "startedAt": "2026-11-24T00:02:08Z",
                            },
                            {
                                "id": "turn-2",
                                "state": "queued",
                                "requestedAt": "2026-11-24T00:49:25Z",
                            },
                        ],
                        "entries": [
                            {"createdAt": "2026-11-24T00:47:40Z", "kind": "activity"}
                        ],
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        open_turn = outcome.foto.sessions[0].open_turn
        self.assertIsNotNone(open_turn)
        assert open_turn is not None
        self.assertEqual(open_turn.id, "turn-1")
        self.assertEqual(
            format_utc_timestamp(open_turn.started_at), "2026-11-24T00:02:08Z"
        )

    def test_empty_entries_are_readable_but_null_ones_are_not(self) -> None:
        cases = (
            ([], True),
            (None, False),
        )
        for entries, expected_readable in cases:
            with self.subTest(entries=entries):
                responses = self._base_responses({**self._session(), "activity": "active"})
                transcript = {
                    "turns": [
                        {"id": "turn-1", "state": "running", "startedAt": "2026-11-24T00:02:08Z"}
                    ]
                }
                transcript["entries"] = entries
                responses[
                    (
                        "/bin/ao",
                        "session",
                        "get",
                        "s-1",
                        "--transcript",
                        "60",
                        "--cap",
                        "400",
                        "--json",
                    )
                ] = CmdResult(returncode=0, stdout=json.dumps({"transcript": transcript}), stderr="")
                outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
                self.assertIsInstance(outcome, FotoOk)
                assert isinstance(outcome, FotoOk)
                self.assertEqual(
                    outcome.foto.sessions[0].progress_readable, expected_readable
                )

    def test_output_without_a_usable_date_is_not_silence(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "turn-1",
                                "state": "running",
                                "startedAt": "2026-11-24T00:02:08Z",
                            }
                        ],
                        "entries": [
                            {"kind": "activity", "createdAt": "ayer"},
                            {"kind": "activity", "summary": "sin fecha"},
                        ],
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNone(session.progress)
        self.assertFalse(session.progress_readable)

    def test_a_superscript_sequence_is_unknown_and_does_not_raise(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "turn-1",
                                "state": "running",
                                "startedAt": "2026-11-24T00:02:08Z",
                            }
                        ],
                        "entries": [
                            {
                                "kind": "activity",
                                "createdAt": "2026-11-24T00:47:40Z",
                                "sequence": 102,
                            },
                            {"kind": "activity", "sequence": "²"},
                        ],
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNone(session.progress)
        self.assertFalse(session.progress_readable)

    def test_an_undated_entry_next_to_an_unsequenced_one_is_unknown(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "turn-1",
                                "state": "running",
                                "startedAt": "2026-11-24T00:02:08Z",
                            }
                        ],
                        "entries": [
                            {"kind": "activity", "createdAt": "2026-11-24T00:47:40Z"},
                            {"kind": "activity", "sequence": 103},
                        ],
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNone(session.progress)
        self.assertFalse(session.progress_readable)

    def test_output_we_cannot_date_after_a_dated_entry_is_unknown(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "turn-1",
                                "state": "running",
                                "startedAt": "2026-11-24T00:02:08Z",
                            }
                        ],
                        "entries": [
                            {
                                "kind": "activity",
                                "createdAt": "2026-11-24T00:47:40Z",
                                "sequence": 102,
                            },
                            {"kind": "activity", "sequence": 103},
                        ],
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNone(session.progress)
        self.assertFalse(session.progress_readable)

    def test_unreadable_entries_are_not_an_empty_transcript(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "turn-1",
                                "state": "running",
                                "startedAt": "2026-11-24T00:02:08Z",
                            }
                        ],
                        "entries": "nope",
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNone(session.progress)
        self.assertFalse(session.progress_readable)
        self.assertIsNotNone(session.open_turn)

    def test_unreadable_date_on_a_running_turn_does_not_stop_the_tick(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [{"id": "turn-x", "state": "running", "requestedAt": "soon"}],
                        "entries": [{"createdAt": "2026-11-24T00:47:40Z", "kind": "activity"}],
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertIsNone(outcome.foto.sessions[0].open_turn)
        self.assertIsNotNone(outcome.foto.sessions[0].progress)

    def test_model_input_entries_are_not_progress(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=self._fixture("ao_0153_session_get_20_hung_turn.json"),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        progress = outcome.foto.sessions[0].progress
        self.assertIsNotNone(progress)
        assert progress is not None
        self.assertEqual(
            format_utc_timestamp(progress.last_entry_at), "2026-11-24T00:47:40Z"
        )

    def test_undated_in_flight_turn_is_skipped_not_fatal(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [{"id": "turn-x", "state": "queued"}],
                        "entries": [{"createdAt": "2026-11-24T00:47:40Z", "kind": "activity"}],
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        session = outcome.foto.sessions[0]
        self.assertIsNone(session.open_turn)
        self.assertIsNotNone(session.progress)

    def test_undated_entries_leave_progress_unknown(self) -> None:
        responses = self._base_responses({**self._session(), "activity": "active"})
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "turn-1",
                                "state": "running",
                                "requestedAt": "2026-11-24T00:02:00Z",
                            }
                        ],
                        "entries": [
                            {"kind": "activity", "activityKind": "command", "summary": "s"},
                            {"createdAt": "not-a-date", "summary": "s"},
                        ],
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertIsNone(outcome.foto.sessions[0].progress)

    def test_real_0153_window_without_turns_retries_with_60_and_uses_its_turn(self) -> None:
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=self._fixture("ao_0153_session_get_20_no_turns.json"),
            stderr="",
        )
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "120", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=self._fixture("ao_0153_session_get_60_with_turns.json"),
            stderr="",
        )
        runner = FakeRunner(responses)
        outcome = read_foto(runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        turn = outcome.foto.sessions[0].last_turn
        self.assertIsNotNone(turn)
        assert turn is not None
        self.assertEqual(turn.state, "completed")
        self.assertEqual(format_utc_timestamp(turn.completed_at), "2026-11-23T18:12:11Z")
        self.assertIn(
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json"),
            runner.calls,
        )
        self.assertIn(
            ("/bin/ao", "session", "get", "s-1", "--transcript", "120", "--cap", "400", "--json"),
            runner.calls,
        )

    def test_real_0153_window_without_turns_in_both_windows_leaves_turn_unknown(self) -> None:
        responses = self._base_responses(self._session())
        for window in ("60", "120"):
            responses[
                ("/bin/ao", "session", "get", "s-1", "--transcript", window, "--cap", "400", "--json")
            ] = CmdResult(
                returncode=0,
                stdout=self._fixture("ao_0153_session_get_20_no_turns.json"),
                stderr="",
            )
        runner = FakeRunner(responses)
        outcome = read_foto(runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        self.assertIsNone(outcome.foto.sessions[0].last_turn)
        self.assertEqual(len([c for c in runner.calls if c[1:3] == ("session", "get")]), 2)

    def test_turns_present_but_not_a_list_leaves_a_gap_without_retry(self) -> None:
        # Rewritten in PR2 (B1): a gap on the project instead of an abort; still no retry.
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps({"transcript": {"turns": "nope", "entries": []}}),
            stderr="",
        )
        runner = FakeRunner(responses)
        outcome = read_foto(runner=runner, ao_bin="/bin/ao")
        self._assert_one_project_gap(
            outcome,
            command="ao session get <session> --transcript 60 --cap 400 --json",
            fault="contract",
            detail="field 'turns' must be a list",
            session_id="s-1",
        )
        self.assertFalse(
            any(c[5:6] == ("120",) for c in runner.calls if c[1:3] == ("session", "get"))
        )

    def test_retry_window_with_unknown_option_leaves_a_gap(self) -> None:
        # Rewritten in PR2 (B1): the wider retry that drifts is a gap, keyed by its template.
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=self._fixture("ao_0153_session_get_20_no_turns.json"),
            stderr="",
        )
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "120", "--cap", "400", "--json")
        ] = CmdResult(returncode=2, stdout="", stderr="unknown option '--cap'")
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self._assert_one_project_gap(
            outcome,
            command="ao session get <session> --transcript 120 --cap 400 --json",
            fault="contract",
            detail="unknown option '--cap'",
            session_id="s-1",
        )


    def test_recovered_turn_from_ao_0154_is_accepted_but_not_healthy(self) -> None:
        responses = self._base_responses(self._session())
        responses[
            ("/bin/ao", "session", "get", "s-1", "--transcript", "60", "--cap", "400", "--json")
        ] = CmdResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "transcript": {
                        "turns": [
                            {
                                "id": "turn-recovered",
                                "state": "recovered",
                                "requestedAt": "2026-11-20T23:48:18Z",
                                "startedAt": "2026-11-20T23:48:18Z",
                                "completedAt": "2026-11-20T23:48:18Z",
                            }
                        ]
                    }
                }
            ),
            stderr="",
        )
        outcome = read_foto(runner=FakeRunner(responses), ao_bin="/bin/ao")
        self.assertIsInstance(outcome, FotoOk)
        turn = outcome.foto.sessions[0].last_turn
        self.assertIsNotNone(turn)
        assert turn is not None
        self.assertEqual(turn.state, "recovered")
        self.assertIsNone(turn.error)


if __name__ == "__main__":
    unittest.main()
