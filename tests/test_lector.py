"""Behavior-focused tests for timbre lector, models, and CLI."""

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
    CmdResult,
    parse_github_repo,
    parse_utc_timestamp,
    read_foto,
    reduce_ci_rollup,
    resolve_ao_binary,
    resolve_gh_binary,
)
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


def _ok(payload: object, *, crlf: bool = False) -> CmdResult:
    text = json.dumps(payload)
    if crlf:
        text = text.replace("\n", "\r\n") + "\r\n"
    return CmdResult(returncode=0, stdout=text, stderr="")


class FakeRunner:
    """Deterministic fake CommandRunner keyed by argv tuples."""

    def __init__(self, responses: dict[tuple[str, ...], CmdResult]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, ...]] = []

    def _synthesized_session_get(self, cmd: list[str]) -> CmdResult | None:
        if not (
            len(cmd) == 9
            and cmd[1] == "session"
            and cmd[2] == "get"
            and cmd[4] == "--transcript"
        ):
            return None
        session_id = cmd[3]
        for key, response in self.responses.items():
            if not (len(key) == 6 and key[1:5] == ("session", "ls", "-a", "--include-terminated")):
                continue
            try:
                payload = json.loads(response.stdout.lstrip("\ufeff"))
            except (json.JSONDecodeError, AttributeError):
                continue
            for session in payload.get("data") or []:
                if session.get("id") != session_id:
                    continue
                last_at = session.get("lastActivityAt")
                activity = session.get("activity")
                state = "running" if activity == "active" else "completed"
                turn: dict[str, object] = {
                    "id": f"turn-{session_id}-{last_at}",
                    "state": state,
                    "requestedAt": last_at,
                }
                if state == "completed":
                    turn["completedAt"] = last_at
                return _ok({"transcript": {"turns": [turn]}})
        return None

    def __call__(self, cmd: list[str], timeout: float) -> CmdResult:
        key = tuple(cmd)
        self.calls.append(key)
        if key in self.responses:
            return self.responses[key]
        synthesized = self._synthesized_session_get(cmd)
        if synthesized is not None:
            return synthesized
        raise AssertionError(f"Unexpected command invoked: {cmd!r}")


def _ao_status_ready() -> dict[str, object]:
    return {
        "state": "ready",
        "pid": 21069,
        "port": 3001,
        "executablePath": MACOS_AO_FALLBACK,
        "startedAt": "2026-11-18T03:22:17.252917Z",
        "uptime": "114h40m20s",
        "health": "ok",
        "ready": "ready",
    }


def _ao_version_ok() -> CmdResult:
    return CmdResult(
        returncode=0,
        stdout="ao version 0.15.3 commit dec37bc9941e built 2026-11-16T15:58:11Z\n",
        stderr="",
    )


class TestTimestampAndParsing(unittest.TestCase):
    def test_parse_utc_timestamp_handles_macos_windows_and_offsets(self) -> None:
        # 5 fractional digits (macOS Go JSON)
        dt5 = parse_utc_timestamp("2026-11-20T17:28:44.37891Z")
        self.assertEqual(dt5, datetime(2026, 11, 20, 17, 28, 44, 378910, tzinfo=timezone.utc))

        # 6 fractional digits (macOS)
        dt6 = parse_utc_timestamp("2026-11-20T17:28:44.378912Z")
        self.assertEqual(dt6, datetime(2026, 11, 20, 17, 28, 44, 378912, tzinfo=timezone.utc))

        # 7 fractional digits (Windows FILETIME / Go)
        dt7 = parse_utc_timestamp("2026-11-20T17:28:44.3789127Z")
        self.assertEqual(dt7, datetime(2026, 11, 20, 17, 28, 44, 378912, tzinfo=timezone.utc))

        # 9 fractional digits (nanoseconds) and explicit offset
        dt9 = parse_utc_timestamp("2026-11-20T10:28:44.123456789-07:00")
        self.assertEqual(dt9, datetime(2026, 11, 20, 17, 28, 44, 123456, tzinfo=timezone.utc))

        # 0 fractional digits
        dt0 = parse_utc_timestamp("2026-11-20T17:28:44+00:00")
        self.assertEqual(dt0, datetime(2026, 11, 20, 17, 28, 44, 0, tzinfo=timezone.utc))

    def test_parse_github_repo(self) -> None:
        self.assertEqual(
            parse_github_repo("git@github.com:gon0801/goncloud-openclaw.git"),
            "gon0801/goncloud-openclaw",
        )
        self.assertEqual(
            parse_github_repo("https://github.com/gon0801/goncloud-openclaw.git"),
            "gon0801/goncloud-openclaw",
        )
        self.assertEqual(
            parse_github_repo("https://github.com/gon0801/goncloud-openclaw"),
            "gon0801/goncloud-openclaw",
        )
        self.assertIsNone(parse_github_repo("/Users/dn/Dev/prueba-pacman-otsi-0e9/origen.git"))
        self.assertIsNone(parse_github_repo("../origen.git"))
        self.assertIsNone(parse_github_repo(None))

    def test_reduce_ci_rollup_mixed_checkrun_and_status_context(self) -> None:
        self.assertEqual(reduce_ci_rollup(None), "none")
        self.assertEqual(reduce_ci_rollup([]), "none")

        # All passing (CheckRun + StatusContext)
        passing_rollup = [
            {
                "__typename": "CheckRun",
                "name": "tests",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            },
            {
                "__typename": "CheckRun",
                "name": "optional-job",
                "status": "COMPLETED",
                "conclusion": "SKIPPED",
            },
            {
                "__typename": "StatusContext",
                "context": "goncloud/ai-review",
                "state": "SUCCESS",
            },
        ]
        self.assertEqual(reduce_ci_rollup(passing_rollup), "passing")

        # Pending overrides passing
        pending_rollup = [
            *passing_rollup,
            {
                "__typename": "CheckRun",
                "name": "build",
                "status": "IN_PROGRESS",
                "conclusion": "",
            },
        ]
        self.assertEqual(reduce_ci_rollup(pending_rollup), "pending")

        # Failing overrides pending and passing (PR #712 style mixed rollup)
        failing_rollup = [
            *pending_rollup,
            {
                "__typename": "StatusContext",
                "context": "ci/deploy-check",
                "state": "FAILURE",
            },
        ]
        self.assertEqual(reduce_ci_rollup(failing_rollup), "failing")

        # Action required / cancelled / timed_out are failing
        for bad in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"):
            self.assertEqual(
                reduce_ci_rollup(
                    [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": bad}]
                ),
                "failing",
            )

    def test_reduce_ci_rollup_stale_or_empty_conclusion_returns_unknown(self) -> None:
        self.assertEqual(reduce_ci_rollup(None), "none")
        self.assertEqual(reduce_ci_rollup([]), "none")

        self.assertEqual(
            reduce_ci_rollup(
                [
                    {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"},
                    {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "STALE"},
                ]
            ),
            "unknown",
        )
        self.assertEqual(
            reduce_ci_rollup(
                [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": ""}]
            ),
            "unknown",
        )
        self.assertEqual(
            reduce_ci_rollup(
                [{"__typename": "StatusContext", "context": "ci/check", "state": "STALE"}]
            ),
            "unknown",
        )


class TestBinaryResolution(unittest.TestCase):
    def test_resolve_ao_binary_macos_fallback(self) -> None:
        resolved = resolve_ao_binary(
            env={},
            which=lambda _name: None,
            platform="darwin",
            exists=lambda p: p == MACOS_AO_FALLBACK,
        )
        self.assertEqual(resolved, MACOS_AO_FALLBACK)

    def test_resolve_ao_binary_windows_fallback(self) -> None:
        win_expected = (
            r"C:\Users\Gon\AppData\Local\Programs\agent-orchestrator\resources\daemon\ao.exe"
        )
        resolved = resolve_ao_binary(
            env={"LOCALAPPDATA": r"C:\Users\Gon\AppData\Local"},
            which=lambda _name: None,
            platform="win32",
            exists=lambda p: p == win_expected,
        )
        self.assertEqual(resolved, win_expected)

    def test_resolve_ao_binary_env_override_wins(self) -> None:
        resolved = resolve_ao_binary(
            env={"TIMBRE_AO_BIN": "/custom/bin/ao"},
            which=lambda _name: "/usr/local/bin/ao",
            platform="darwin",
            exists=lambda _p: False,
        )
        self.assertEqual(resolved, "/custom/bin/ao")

    def test_resolve_gh_binary_macos_and_windows_fallbacks(self) -> None:
        self.assertEqual(
            resolve_gh_binary(
                env={"HOME": "/Users/dn"},
                which=lambda _name: None,
                platform="darwin",
                exists=lambda p: p == "/opt/homebrew/bin/gh",
            ),
            "/opt/homebrew/bin/gh",
        )
        self.assertEqual(
            resolve_gh_binary(
                env={"ProgramFiles": r"C:\Program Files"},
                which=lambda _name: None,
                platform="win32",
                exists=lambda p: p == r"C:\Program Files\GitHub CLI\gh.exe",
            ),
            r"C:\Program Files\GitHub CLI\gh.exe",
        )


class TestReadFoto(unittest.TestCase):
    def test_happy_path_live_orchestrator_worker_terminated_reviews_and_pr712_rollup(
        self,
    ) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {
                        "projects": [
                            {"id": "proj-openclaw", "name": "OpenClaw"},
                            {"id": "proj-openclaw-mirror", "name": "OpenClaw Mirror"},
                            {"id": "prueba-pacman-otsi-0e9", "name": "Pac-Man"},
                        ]
                    }
                ),
                ("/bin/ao", "project", "get", "proj-openclaw", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "proj-openclaw",
                            "repo": "git@github.com:gon0801/goncloud-openclaw.git",
                        },
                    }
                ),
                ("/bin/ao", "project", "get", "proj-openclaw-mirror", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "proj-openclaw-mirror",
                            "repo": "https://github.com/gon0801/goncloud-openclaw.git",
                        },
                    }
                ),
                ("/bin/ao", "project", "get", "prueba-pacman-otsi-0e9", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "prueba-pacman-otsi-0e9",
                            "repo": "/Users/dn/Dev/prueba-pacman-otsi-0e9/origen.git",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "proj-openclaw-1",
                                "projectId": "proj-openclaw",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T20:00:00.12345Z",
                                "updatedAt": "2026-11-22T20:00:00.12345Z",
                            },
                            {
                                "id": "proj-openclaw-2",
                                "projectId": "proj-openclaw",
                                "role": "worker",
                                "status": "working",
                                "activity": "active",
                                "prs": [{"number": 712, "ci": "passing", "review": "none"}],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T21:15:00.555555Z",
                                "updatedAt": "2026-11-22T21:15:01.000001Z",
                            },
                            {
                                "id": "proj-openclaw-mirror-1",
                                "projectId": "proj-openclaw-mirror",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T19:00:00Z",
                                "updatedAt": "2026-11-22T19:00:00Z",
                            },
                            {
                                "id": "proj-openclaw-0",
                                "projectId": "proj-openclaw",
                                "role": "worker",
                                "status": "merged",
                                "activity": "exited",
                                "prs": [{"number": 700}],
                                "isTerminated": True,
                                "lastActivityAt": "2026-11-21T10:00:00Z",
                                "updatedAt": "2026-11-21T10:00:00Z",
                            },
                        ]
                    }
                ),
                ("/bin/ao", "review", "ls", "proj-openclaw-2", "--json"): _ok(
                    {
                        "reviewerHandleId": "",
                        "reviews": [
                            {
                                "prUrl": "https://github.com/gon0801/goncloud-openclaw/pull/712",
                                "prNumber": 712,
                                "targetSha": "965377c0ddc0c9aeecbaa453660bc43b1dc41644",
                                "status": "complete",
                                "latestRun": {
                                    "id": "run-712-a",
                                    "sessionId": "proj-openclaw-2",
                                    "targetSha": "965377c0ddc0c9aeecbaa453660bc43b1dc41644",
                                    "status": "complete",
                                    "verdict": "approved",
                                    "createdAt": "2026-11-22T21:10:00.404518Z",
                                },
                            },
                            {
                                "prUrl": "https://github.com/gon0801/goncloud-openclaw/pull/713",
                                "prNumber": 713,
                                "targetSha": "b3a5848ea668a9cd8cca0da9d9ebef9516db0db1",
                                "status": "ineligible",
                            },
                        ],
                    }
                ),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-openclaw",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): _ok(
                    [
                        {
                            "number": 712,
                            "state": "OPEN",
                            "headRefOid": "965377c0ddc0c9aeecbaa453660bc43b1dc41644",
                            "updatedAt": "2026-11-22T21:12:00Z",
                            "statusCheckRollup": [
                                {
                                    "__typename": "CheckRun",
                                    "name": "ci / pytest",
                                    "status": "COMPLETED",
                                    "conclusion": "SUCCESS",
                                },
                                {
                                    "__typename": "StatusContext",
                                    "context": "goncloud/ai-review",
                                    "state": "PENDING",
                                },
                            ],
                        }
                    ]
                ),
            }
        )

        fixed_now = datetime(2026, 11, 22, 22, 0, 0, tzinfo=timezone.utc)
        outcome = read_foto(
            machine="macbook-pro",
            runner=runner,
            ao_bin="/bin/ao",
            gh_bin="/bin/gh",
            now=lambda: fixed_now,
        )

        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        foto = outcome.foto
        self.assertEqual(foto.schema_version, SCHEMA_VERSION)
        self.assertEqual(foto.machine, "macbook-pro")
        self.assertEqual(foto.ao_version, "0.15.3")
        self.assertEqual(len(foto.projects), 3)
        self.assertEqual(foto.projects[2].github_repo, None)
        self.assertEqual(len(foto.sessions), 4)
        self.assertEqual(foto.sessions[1].pr_numbers, (712,))

        # Only live worker queried for reviews; review without latestRun omitted
        review_calls = [c for c in runner.calls if len(c) > 2 and c[1] == "review"]
        self.assertEqual(review_calls, [("/bin/ao", "review", "ls", "proj-openclaw-2", "--json")])
        self.assertEqual(len(foto.reviews), 1)
        self.assertEqual(foto.reviews[0].run_id, "run-712-a")
        self.assertEqual(foto.reviews[0].verdict, "approved")

        # gh pr list called once (deduplicated); PR #712 attributed only to its claiming project
        gh_calls = [c for c in runner.calls if c[0] == "/bin/gh"]
        self.assertEqual(len(gh_calls), 1)
        self.assertEqual(len(foto.open_prs), 1)
        self.assertEqual(foto.open_prs[0].project_id, "proj-openclaw")
        self.assertEqual(foto.open_prs[0].ci_state, "pending")
        self.assertEqual(foto.gh_errors, ())

        # Round-trip to_dict / from_dict preserves exact equality and Z suffix
        serialized = foto.to_dict()
        self.assertTrue(serialized["captured_at"].endswith("Z"))
        self.assertEqual(Foto.from_dict(serialized), foto)

    def test_windows_seven_digit_timestamps_and_crlf_output(self) -> None:
        runner = FakeRunner(
            {
                ("ao.exe", "status", "--json"): _ok(_ao_status_ready(), crlf=True),
                ("ao.exe", "--version"): CmdResult(
                    returncode=0,
                    stdout="ao version 0.15.3 commit dec37bc9941e\r\n",
                    stderr="",
                ),
                ("ao.exe", "project", "ls", "--json"): _ok({"projects": []}, crlf=True),
                ("ao.exe", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "win-1",
                                "projectId": "proj-win",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T18:05:12.1234567Z",
                                "updatedAt": "2026-11-22T18:05:13.7654321Z",
                            }
                        ]
                    },
                    crlf=True,
                ),
            }
        )
        outcome = read_foto(machine="gon-pc", runner=runner, ao_bin="ao.exe", gh_bin="gh.exe")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(
            outcome.foto.sessions[0].last_activity_at,
            datetime(2026, 11, 22, 18, 5, 12, 123456, tzinfo=timezone.utc),
        )

    def test_daemon_offline_on_nonzero_status_or_not_ready_state(self) -> None:
        runner_nonzero = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): CmdResult(
                    returncode=1, stdout="", stderr="Error: daemon is not running\n"
                )
            }
        )
        out1 = read_foto(runner=runner_nonzero, ao_bin="/bin/ao")
        self.assertIsInstance(out1, DaemonOffline)
        assert isinstance(out1, DaemonOffline)
        self.assertIn("daemon is not running", out1.reason)

        runner_starting = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok({"state": "starting"}),
            }
        )
        out2 = read_foto(runner=runner_starting, ao_bin="/bin/ao")
        self.assertIsInstance(out2, DaemonOffline)
        assert isinstance(out2, DaemonOffline)
        self.assertIn("starting", out2.reason)

    def test_a_session_item_missing_a_required_field_freezes_only_its_project(self) -> None:
        # Rewritten in PR2 (B1): this test pinned the whole read aborting with a
        # contract error. A readable `projectId` now leaves a PROJECT gap there.
        for missing_field in ("role", "lastActivityAt"):
            session_item: dict[str, object] = {
                "id": "s-1",
                "projectId": "p-1",
                "role": "worker",
                "status": "idle",
                "activity": "idle",
                "prs": [],
                "isTerminated": False,
                "lastActivityAt": "2026-11-22T20:00:00Z",
                "updatedAt": "2026-11-22T20:00:00Z",
            }
            del session_item[missing_field]

            runner = FakeRunner(
                {
                    ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                    ("/bin/ao", "--version"): _ao_version_ok(),
                    ("/bin/ao", "project", "ls", "--json"): _ok({"projects": []}),
                    ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                        {"data": [session_item]}
                    ),
                }
            )
            outcome = read_foto(runner=runner, ao_bin="/bin/ao")
            self.assertIsInstance(outcome, FotoOk)
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.ao_version, "0.15.3")
            self.assertEqual(outcome.foto.sessions, ())
            self.assertEqual(
                outcome.foto.gaps,
                (
                    ReadGap(
                        scope=GapScope.PROJECT,
                        command="ao session ls -a --include-terminated --json",
                        fault="contract",
                        detail=f"missing or invalid required field {missing_field!r}",
                        project_ids=("p-1",),
                        session_id="s-1",
                    ),
                ),
            )
            self.assertEqual(outcome.foto.unread_projects(), frozenset({"p-1"}))

    def test_gh_failure_degrades_gracefully_and_preserves_ao_data(self) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {"projects": [{"id": "p-gh"}]}
                ),
                ("/bin/ao", "project", "get", "p-gh", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "p-gh",
                            "repo": "https://github.com/gon0801/goncloud-openclaw",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "p-gh-1",
                                "projectId": "p-gh",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T20:00:00Z",
                                "updatedAt": "2026-11-22T20:00:00Z",
                            }
                        ]
                    }
                ),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-openclaw",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): CmdResult(returncode=124, stdout="", stderr="command timed out after 15s"),
            }
        )
        outcome = read_foto(runner=runner, ao_bin="/bin/ao", gh_bin="/bin/gh")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(len(outcome.foto.sessions), 1)
        self.assertEqual(outcome.foto.open_prs, ())
        self.assertEqual(len(outcome.foto.gh_errors), 1)
        self.assertIn("gon0801/goncloud-openclaw", outcome.foto.gh_errors[0])
        self.assertEqual(outcome.foto.failed_gh_repos, ("gon0801/goncloud-openclaw",))
        self.assertEqual(Foto.from_dict(outcome.foto.to_dict()), outcome.foto)

    def test_local_non_github_project_skips_gh_pr_list(self) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {"projects": [{"id": "prueba-pacman-otsi-0e9"}]}
                ),
                ("/bin/ao", "project", "get", "prueba-pacman-otsi-0e9", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "prueba-pacman-otsi-0e9",
                            "repo": "/Users/dn/Dev/prueba-pacman-otsi-0e9/origen.git",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "prueba-pacman-otsi-0e9-1",
                                "projectId": "prueba-pacman-otsi-0e9",
                                "role": "worker",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T20:00:00Z",
                                "updatedAt": "2026-11-22T20:00:00Z",
                            }
                        ]
                    }
                ),
                ("/bin/ao", "review", "ls", "prueba-pacman-otsi-0e9-1", "--json"): _ok(
                    {"reviewerHandleId": "", "reviews": []}
                ),
            }
        )
        outcome = read_foto(runner=runner, ao_bin="/bin/ao", gh_bin="/bin/gh")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertFalse(any(c[0] == "/bin/gh" for c in runner.calls))
        self.assertEqual(outcome.foto.gh_errors, ())

    def test_repo_cache_hits_within_ttl_and_refreshes_on_unknown_or_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "repo_cache.json"
            t0 = datetime(2026, 11, 22, 20, 0, 0, tzinfo=timezone.utc)

            base_responses = {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {"projects": [{"id": "p-cached"}]}
                ),
                ("/bin/ao", "project", "get", "p-cached", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "p-cached",
                            "repo": "https://github.com/gon0801/repo-a",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {"data": []}
                ),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/repo-a",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): _ok([]),
            }

            # Run 1: populates cache
            r1 = FakeRunner(base_responses)
            out1 = read_foto(
                runner=r1,
                ao_bin="/bin/ao",
                gh_bin="/bin/gh",
                repo_cache_path=cache_path,
                cache_ttl_seconds=900,
                now=lambda: t0,
            )
            self.assertIsInstance(out1, FotoOk)
            self.assertTrue(cache_path.exists())
            self.assertEqual(
                sum(1 for c in r1.calls if len(c) > 2 and c[1] == "project" and c[2] == "get"),
                1,
            )

            # Run 2 (within TTL): skips `ao project get`
            r2_responses = dict(base_responses)
            del r2_responses[("/bin/ao", "project", "get", "p-cached", "--json")]
            r2 = FakeRunner(r2_responses)
            out2 = read_foto(
                runner=r2,
                ao_bin="/bin/ao",
                gh_bin="/bin/gh",
                repo_cache_path=cache_path,
                cache_ttl_seconds=900,
                now=lambda: t0 + timedelta(seconds=300),
            )
            self.assertIsInstance(out2, FotoOk)
            assert isinstance(out2, FotoOk)
            self.assertEqual(out2.foto.projects[0].github_repo, "gon0801/repo-a")
            self.assertEqual(
                sum(1 for c in r2.calls if len(c) > 2 and c[1] == "project" and c[2] == "get"),
                0,
            )

            # Run 3 (new unknown project within TTL): only fetches unknown project
            r3_responses = dict(r2_responses)
            r3_responses[("/bin/ao", "project", "ls", "--json")] = _ok(
                {"projects": [{"id": "p-cached"}, {"id": "p-new"}]}
            )
            r3_responses[("/bin/ao", "project", "get", "p-new", "--json")] = _ok(
                {
                    "status": "ok",
                    "project": {
                        "id": "p-new",
                        "repo": "git@github.com:gon0801/repo-b.git",
                    },
                }
            )
            r3_responses[
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/repo-b",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                )
            ] = _ok([])
            r3 = FakeRunner(r3_responses)
            out3 = read_foto(
                runner=r3,
                ao_bin="/bin/ao",
                gh_bin="/bin/gh",
                repo_cache_path=cache_path,
                cache_ttl_seconds=900,
                now=lambda: t0 + timedelta(seconds=400),
            )
            self.assertIsInstance(out3, FotoOk)
            get_calls_r3 = [
                c for c in r3.calls if len(c) > 2 and c[1] == "project" and c[2] == "get"
            ]
            self.assertEqual(
                get_calls_r3, [("/bin/ao", "project", "get", "p-new", "--json")]
            )

            # Run 4 (expired TTL): refreshes p-cached
            r4 = FakeRunner(base_responses)
            out4 = read_foto(
                runner=r4,
                ao_bin="/bin/ao",
                gh_bin="/bin/gh",
                repo_cache_path=cache_path,
                cache_ttl_seconds=900,
                now=lambda: t0 + timedelta(seconds=901),
            )
            self.assertIsInstance(out4, FotoOk)
            self.assertEqual(
                sum(1 for c in r4.calls if len(c) > 2 and c[1] == "project" and c[2] == "get"),
                1,
            )

    def test_repo_cache_keeps_production_bytes_sorted_ascii_and_ordered(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "repo_cache.json"
            t0 = datetime(2026, 11, 22, 20, 0, 0, tzinfo=timezone.utc)
            runner = FakeRunner(
                {
                    ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                    ("/bin/ao", "--version"): _ao_version_ok(),
                    ("/bin/ao", "project", "ls", "--json"): _ok(
                        {"projects": [{"id": "café"}]}
                    ),
                    ("/bin/ao", "project", "get", "café", "--json"): _ok(
                        {
                            "status": "ok",
                            "project": {
                                "id": "café",
                                "repo": "https://github.com/gon0801/repo-cafe",
                            },
                        }
                    ),
                    (
                        "/bin/ao",
                        "session",
                        "ls",
                        "-a",
                        "--include-terminated",
                        "--json",
                    ): _ok({"data": []}),
                    (
                        "/bin/gh",
                        "pr",
                        "list",
                        "--repo",
                        "gon0801/repo-cafe",
                        "--state",
                        "open",
                        "--limit",
                        "200",
                        "--json",
                        "number,state,headRefOid,updatedAt,statusCheckRollup",
                    ): _ok([]),
                }
            )

            outcome = read_foto(
                runner=runner,
                ao_bin="/bin/ao",
                gh_bin="/bin/gh",
                repo_cache_path=cache_path,
                cache_ttl_seconds=900,
                now=lambda: t0,
            )
            self.assertIsInstance(outcome, FotoOk)

            # Byte for byte what `0f310c2` wrote: root keys sorted (`entries`
            # before `version`), the non-ASCII project id escaped, two-space indent
            # and a trailing newline. The base opened the file in text mode, so the
            # newlines are the platform's.
            expected = (
                "{\n"
                '  "entries": {\n'
                '    "caf\\u00e9": {\n'
                '      "cached_at": "2026-11-22T20:00:00Z",\n'
                '      "github_repo": "gon0801/repo-cafe"\n'
                "    }\n"
                "  },\n"
                '  "version": 1\n'
                "}\n"
            ).replace("\n", os.linesep)
            self.assertEqual(cache_path.read_bytes(), expected.encode("utf-8"))

    def test_terminated_orchestrator_project_still_fetches_open_prs_for_f4(self) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {"projects": [{"id": "orbit-temporada-01"}]}
                ),
                ("/bin/ao", "project", "get", "orbit-temporada-01", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "orbit-temporada-01",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "orbit-temporada-01-1",
                                "projectId": "orbit-temporada-01",
                                "role": "orchestrator",
                                "status": "terminated",
                                "activity": "exited",
                                "prs": [],
                                "isTerminated": True,
                                "lastActivityAt": "2026-11-22T02:51:24Z",
                                "updatedAt": "2026-11-22T02:51:24Z",
                            }
                        ]
                    }
                ),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-Orbit",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): _ok(
                    [
                        {
                            "number": 735,
                            "state": "OPEN",
                            "headRefOid": "abc12345",
                            "updatedAt": "2026-11-22T02:50:00Z",
                            "statusCheckRollup": [],
                        }
                    ]
                ),
            }
        )
        outcome = read_foto(runner=runner, ao_bin="/bin/ao", gh_bin="/bin/gh")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(len(outcome.foto.open_prs), 1)
        self.assertEqual(outcome.foto.open_prs[0].number, 735)
        self.assertEqual(outcome.foto.open_prs[0].project_id, "orbit-temporada-01")

    def test_status_contract_drift_returns_cli_contract_error(self) -> None:
        drift_runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): CmdResult(
                    returncode=1, stdout="", stderr="Error: unknown flag: --json\n"
                ),
                ("/bin/ao", "--version"): CmdResult(
                    returncode=0, stdout="ao version 0.16.0\n", stderr=""
                ),
            }
        )
        out_drift = read_foto(runner=drift_runner, ao_bin="/bin/ao")
        self.assertIsInstance(out_drift, CliContractError)
        assert isinstance(out_drift, CliContractError)
        self.assertEqual(out_drift.ao_version, "0.16.0")
        self.assertEqual(out_drift.command, "ao status --json")
        self.assertIn("unknown flag", out_drift.detail)

        for msg in ("connection refused", "daemon not running"):
            offline_runner = FakeRunner(
                {
                    ("/bin/ao", "status", "--json"): CmdResult(
                        returncode=1, stdout="", stderr=msg
                    )
                }
            )
            out_off = read_foto(runner=offline_runner, ao_bin="/bin/ao")
            self.assertIsInstance(out_off, DaemonOffline)

        timeout_runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): CmdResult(
                    returncode=124,
                    stdout="",
                    stderr="command timed out after 10s: /bin/ao status --json",
                )
            }
        )
        out_timeout = read_foto(runner=timeout_runner, ao_bin="/bin/ao")
        self.assertIsInstance(out_timeout, DaemonOffline)

    def test_leading_dash_project_or_session_id_and_bad_repo_cache(self) -> None:
        # 1. Malformed project ID starting with '-' -> CliContractError (never LockViolationError)
        bad_proj_runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {"projects": [{"id": "-malformed-project"}]}
                ),
            }
        )
        out_proj = read_foto(runner=bad_proj_runner, ao_bin="/bin/ao")
        self.assertIsInstance(out_proj, CliContractError)

        # 2. Malformed worker session ID starting with '-' -> a PROJECT gap on its project,
        #    never LockViolationError and never an argv carrying it (PR2: no longer an abort)
        bad_sess_runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok({"projects": []}),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "-bad-worker",
                                "projectId": "proj-a",
                                "role": "worker",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T20:00:00Z",
                                "updatedAt": "2026-11-22T20:00:00Z",
                            }
                        ]
                    }
                ),
            }
        )
        out_sess = read_foto(runner=bad_sess_runner, ao_bin="/bin/ao")
        self.assertIsInstance(out_sess, FotoOk)
        assert isinstance(out_sess, FotoOk)
        self.assertEqual(out_sess.foto.sessions, ())
        self.assertEqual(
            [(g.scope, g.project_ids, g.session_id, g.detail) for g in out_sess.foto.gaps],
            [(GapScope.PROJECT, ("proj-a",), None, "invalid required field 'id': '-bad-worker'")],
        )
        self.assertFalse(any("-bad-worker" in call for call in bad_sess_runner.calls))

        # 3. Poisoned repo_cache.json entry -> ignored, falls back to `ao project get`
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "repo_cache.json"
            t0 = datetime(2026, 11, 22, 20, 0, 0, tzinfo=timezone.utc)
            cache_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "entries": {
                            "proj-a": {
                                "github_repo": "--evil-flag",
                                "cached_at": "2026-11-22T19:59:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            cache_runner = FakeRunner(
                {
                    ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                    ("/bin/ao", "--version"): _ao_version_ok(),
                    ("/bin/ao", "project", "ls", "--json"): _ok(
                        {"projects": [{"id": "proj-a"}]}
                    ),
                    ("/bin/ao", "project", "get", "proj-a", "--json"): _ok(
                        {
                            "status": "ok",
                            "project": {
                                "id": "proj-a",
                                "repo": "https://github.com/gon0801/good-repo",
                            },
                        }
                    ),
                    ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                        {"data": []}
                    ),
                    (
                        "/bin/gh",
                        "pr",
                        "list",
                        "--repo",
                        "gon0801/good-repo",
                        "--state",
                        "open",
                        "--limit",
                        "200",
                        "--json",
                        "number,state,headRefOid,updatedAt,statusCheckRollup",
                    ): _ok([]),
                }
            )
            out_cache = read_foto(
                runner=cache_runner,
                ao_bin="/bin/ao",
                gh_bin="/bin/gh",
                repo_cache_path=cache_path,
                now=lambda: t0,
            )
            self.assertIsInstance(out_cache, FotoOk)
            assert isinstance(out_cache, FotoOk)
            self.assertEqual(out_cache.foto.projects[0].github_repo, "gon0801/good-repo")

    def test_case_insensitive_github_repo_dedupe_prevents_pr_leak(self) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {
                        "projects": [
                            {"id": "goncloud-orbit"},
                            {"id": "orbit-temporada-01"},
                        ]
                    }
                ),
                ("/bin/ao", "project", "get", "goncloud-orbit", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "goncloud-orbit",
                            "repo": "git@github.com:gon0801/goncloud-orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "project", "get", "orbit-temporada-01", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "orbit-temporada-01",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "goncloud-orbit-1",
                                "projectId": "goncloud-orbit",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T10:00:00Z",
                                "updatedAt": "2026-11-22T10:00:00Z",
                            },
                            {
                                "id": "orbit-temporada-01-1",
                                "projectId": "orbit-temporada-01",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T20:00:00Z",
                                "updatedAt": "2026-11-22T20:00:00Z",
                            },
                            {
                                "id": "orbit-temporada-01-2",
                                "projectId": "orbit-temporada-01",
                                "role": "worker",
                                "status": "working",
                                "activity": "active",
                                "prs": [{"number": 712}],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T20:05:00Z",
                                "updatedAt": "2026-11-22T20:05:00Z",
                            },
                        ]
                    }
                ),
                ("/bin/ao", "review", "ls", "orbit-temporada-01-2", "--json"): _ok(
                    {"reviews": []}
                ),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-orbit",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): _ok(
                    [
                        {
                            "number": 712,
                            "state": "OPEN",
                            "headRefOid": "sha712",
                            "updatedAt": "2026-11-22T20:04:00Z",
                            "statusCheckRollup": [],
                        }
                    ]
                ),
            }
        )
        outcome = read_foto(runner=runner, ao_bin="/bin/ao", gh_bin="/bin/gh")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        gh_calls = [c for c in runner.calls if c[0] == "/bin/gh"]
        self.assertEqual(len(gh_calls), 1)
        self.assertEqual(
            [(pr.project_id, pr.number) for pr in outcome.foto.open_prs],
            [("orbit-temporada-01", 712)],
        )

    def test_shared_repo_unowned_pr_attributes_to_crashed_project_not_finished_idle_project(
        self,
    ) -> None:
        captured = datetime(2026, 11, 22, 18, 0, 0, tzinfo=timezone.utc)
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {
                        "projects": [
                            {"id": "goncloud-orbit"},
                            {"id": "orbit-temporada-01"},
                        ]
                    }
                ),
                ("/bin/ao", "project", "get", "goncloud-orbit", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "goncloud-orbit",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "project", "get", "orbit-temporada-01", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "orbit-temporada-01",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "goncloud-orbit-1",
                                "projectId": "goncloud-orbit",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T10:00:00Z",
                                "updatedAt": "2026-11-22T10:00:00Z",
                            },
                            {
                                "id": "orbit-temporada-01-1",
                                "projectId": "orbit-temporada-01",
                                "role": "orchestrator",
                                "status": "terminated",
                                "activity": "exited",
                                "prs": [],
                                "isTerminated": True,
                                "lastActivityAt": "2026-11-22T17:50:00Z",
                                "updatedAt": "2026-11-22T17:50:00Z",
                            },
                        ]
                    }
                ),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-Orbit",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): _ok(
                    [
                        {
                            "number": 735,
                            "state": "OPEN",
                            "headRefOid": "sha735",
                            "updatedAt": "2026-11-22T12:00:00Z",
                            "statusCheckRollup": [],
                        }
                    ]
                ),
            }
        )
        outcome = read_foto(
            runner=runner, ao_bin="/bin/ao", gh_bin="/bin/gh", now=lambda: captured
        )
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(
            [(pr.project_id, pr.number) for pr in outcome.foto.open_prs],
            [("orbit-temporada-01", 735)],
        )
        # Unowned PRs (not in any local session's pr_numbers or reviews) must not trigger F4
        # so PRs opened on other machines sharing this repo do not fire false alerts.
        hechos = detect(outcome.foto).hechos
        self.assertEqual(hechos, ())

    def test_shared_repo_unowned_pr_does_not_attribute_to_historical_finished_project(
        self,
    ) -> None:
        captured = datetime(2026, 11, 22, 18, 0, 0, tzinfo=timezone.utc)

        # Subcase A: orbit-old finished last month; orbit-current has live orch + active worker
        runner_active = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {
                        "projects": [
                            {"id": "orbit-old"},
                            {"id": "orbit-current"},
                        ]
                    }
                ),
                ("/bin/ao", "project", "get", "orbit-old", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "orbit-old",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "project", "get", "orbit-current", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "orbit-current",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "orbit-old-1",
                                "projectId": "orbit-old",
                                "role": "orchestrator",
                                "status": "terminated",
                                "activity": "exited",
                                "prs": [],
                                "isTerminated": True,
                                "lastActivityAt": "2026-10-20T12:00:00Z",
                                "updatedAt": "2026-10-20T12:00:00Z",
                            },
                            {
                                "id": "orbit-current-1",
                                "projectId": "orbit-current",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T17:50:00Z",
                                "updatedAt": "2026-11-22T17:50:00Z",
                            },
                            {
                                "id": "orbit-current-2",
                                "projectId": "orbit-current",
                                "role": "worker",
                                "status": "working",
                                "activity": "active",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T17:59:00Z",
                                "updatedAt": "2026-11-22T17:59:00Z",
                            },
                        ]
                    }
                ),
                ("/bin/ao", "review", "ls", "orbit-current-2", "--json"): _ok({"reviews": []}),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-Orbit",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): _ok(
                    [
                        {
                            "number": 800,
                            "state": "OPEN",
                            "headRefOid": "sha800",
                            "updatedAt": "2026-11-22T17:58:00Z",
                            "statusCheckRollup": [],
                        }
                    ]
                ),
            }
        )
        out_active = read_foto(
            runner=runner_active, ao_bin="/bin/ao", gh_bin="/bin/gh", now=lambda: captured
        )
        self.assertIsInstance(out_active, FotoOk)
        assert isinstance(out_active, FotoOk)
        self.assertEqual(
            [(pr.project_id, pr.number) for pr in out_active.foto.open_prs],
            [("orbit-current", 800)],
        )
        self.assertEqual(detect(out_active.foto).hechos, ())

        # Subcase B: orbit-old finished last month; orbit-current has live idle orch (0 workers)
        runner_idle = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {
                        "projects": [
                            {"id": "orbit-old"},
                            {"id": "orbit-current"},
                        ]
                    }
                ),
                ("/bin/ao", "project", "get", "orbit-old", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "orbit-old",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "project", "get", "orbit-current", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "orbit-current",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "orbit-old-1",
                                "projectId": "orbit-old",
                                "role": "orchestrator",
                                "status": "terminated",
                                "activity": "exited",
                                "prs": [],
                                "isTerminated": True,
                                "lastActivityAt": "2026-10-20T12:00:00Z",
                                "updatedAt": "2026-10-20T12:00:00Z",
                            },
                            {
                                "id": "orbit-current-1",
                                "projectId": "orbit-current",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T17:30:00Z",
                                "updatedAt": "2026-11-22T17:30:00Z",
                            },
                        ]
                    }
                ),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-Orbit",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): _ok(
                    [
                        {
                            "number": 801,
                            "state": "OPEN",
                            "headRefOid": "sha801",
                            "updatedAt": "2026-11-22T17:45:00Z",
                            "statusCheckRollup": [],
                        }
                    ]
                ),
            }
        )
        out_idle = read_foto(
            runner=runner_idle, ao_bin="/bin/ao", gh_bin="/bin/gh", now=lambda: captured
        )
        self.assertIsInstance(out_idle, FotoOk)
        assert isinstance(out_idle, FotoOk)
        self.assertEqual(
            [(pr.project_id, pr.number) for pr in out_idle.foto.open_prs],
            [("orbit-current", 801)],
        )
        self.assertEqual(detect(out_idle.foto).hechos, ())

    def test_shared_repo_recent_crash_not_masked_by_sibling_live_worker(self) -> None:
        captured = datetime(2026, 11, 22, 18, 0, 0, tzinfo=timezone.utc)
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {
                        "projects": [
                            {"id": "proj-crashed"},
                            {"id": "proj-sibling"},
                        ]
                    }
                ),
                ("/bin/ao", "project", "get", "proj-crashed", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "proj-crashed",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "project", "get", "proj-sibling", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "proj-sibling",
                            "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "proj-crashed-1",
                                "projectId": "proj-crashed",
                                "role": "orchestrator",
                                "status": "terminated",
                                "activity": "exited",
                                "prs": [],
                                "isTerminated": True,
                                "lastActivityAt": "2026-11-22T17:50:00Z",
                                "updatedAt": "2026-11-22T17:50:00Z",
                            },
                            {
                                "id": "proj-sibling-1",
                                "projectId": "proj-sibling",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T17:55:00Z",
                                "updatedAt": "2026-11-22T17:55:00Z",
                            },
                            {
                                "id": "proj-sibling-2",
                                "projectId": "proj-sibling",
                                "role": "worker",
                                "status": "working",
                                "activity": "active",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-22T17:59:00Z",
                                "updatedAt": "2026-11-22T17:59:00Z",
                            },
                        ]
                    }
                ),
                ("/bin/ao", "review", "ls", "proj-sibling-2", "--json"): _ok({"reviews": []}),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-Orbit",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): _ok(
                    [
                        {
                            "number": 735,
                            "state": "OPEN",
                            "headRefOid": "sha735",
                            "updatedAt": "2026-11-22T12:00:00Z",
                            "statusCheckRollup": [],
                        }
                    ]
                ),
            }
        )
        outcome = read_foto(
            runner=runner, ao_bin="/bin/ao", gh_bin="/bin/gh", now=lambda: captured
        )
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertIn(
            ("proj-crashed", 735),
            [(pr.project_id, pr.number) for pr in outcome.foto.open_prs],
        )
        # Unowned PR #735 does not trigger F4 unless owned by a local session/review.
        hechos = detect(outcome.foto).hechos
        self.assertEqual(hechos, ())

    def test_shared_repo_crashed_pr_attribution_stable_across_24h_wall_clock(self) -> None:
        responses = {
            ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
            ("/bin/ao", "--version"): _ao_version_ok(),
            ("/bin/ao", "project", "ls", "--json"): _ok(
                {
                    "projects": [
                        {"id": "goncloud-orbit"},
                        {"id": "orbit-temporada-01"},
                    ]
                }
            ),
            ("/bin/ao", "project", "get", "goncloud-orbit", "--json"): _ok(
                {
                    "status": "ok",
                    "project": {
                        "id": "goncloud-orbit",
                        "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                    },
                }
            ),
            ("/bin/ao", "project", "get", "orbit-temporada-01", "--json"): _ok(
                {
                    "status": "ok",
                    "project": {
                        "id": "orbit-temporada-01",
                        "repo": "git@github.com:gon0801/goncloud-Orbit.git",
                    },
                }
            ),
            ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                {
                    "data": [
                        {
                            "id": "goncloud-orbit-1",
                            "projectId": "goncloud-orbit",
                            "role": "orchestrator",
                            "status": "idle",
                            "activity": "idle",
                            "prs": [],
                            "isTerminated": False,
                            "lastActivityAt": "2026-11-22T10:00:00Z",
                            "updatedAt": "2026-11-22T10:00:00Z",
                        },
                        {
                            "id": "orbit-temporada-01-1",
                            "projectId": "orbit-temporada-01",
                            "role": "orchestrator",
                            "status": "terminated",
                            "activity": "exited",
                            "prs": [],
                            "isTerminated": True,
                            "lastActivityAt": "2026-11-22T17:50:00Z",
                            "updatedAt": "2026-11-22T17:50:00Z",
                        },
                    ]
                }
            ),
            (
                "/bin/gh",
                "pr",
                "list",
                "--repo",
                "gon0801/goncloud-Orbit",
                "--state",
                "open",
                "--limit",
                "200",
                "--json",
                "number,state,headRefOid,updatedAt,statusCheckRollup",
            ): _ok(
                [
                    {
                        "number": 735,
                        "state": "OPEN",
                        "headRefOid": "sha735",
                        "updatedAt": "2026-11-22T12:00:00Z",
                        "statusCheckRollup": [],
                    }
                ]
            ),
        }

        t_monday = datetime(2026, 11, 22, 18, 0, 0, tzinfo=timezone.utc)
        t_tuesday_after_24h = datetime(2026, 11, 23, 20, 0, 0, tzinfo=timezone.utc)

        for label, captured in (("before_24h", t_monday), ("after_24h", t_tuesday_after_24h)):
            with self.subTest(when=label):
                out = read_foto(
                    runner=FakeRunner(responses),
                    ao_bin="/bin/ao",
                    gh_bin="/bin/gh",
                    now=lambda t=captured: t,
                )
                self.assertIsInstance(out, FotoOk)
                assert isinstance(out, FotoOk)
                self.assertEqual(
                    [(pr.project_id, pr.number) for pr in out.foto.open_prs],
                    [("orbit-temporada-01", 735)],
                )
                # Unowned PR #735 does not trigger F4 across multi-machine shared repos.
                hechos = detect(out.foto).hechos
                self.assertEqual(hechos, ())

    def test_standalone_projectless_session_is_skipped_without_blinding_projects(self) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok(
                    {"projects": [{"id": "proj-flex", "name": "Flex"}]}
                ),
                ("/bin/ao", "project", "get", "proj-flex", "--json"): _ok(
                    {
                        "status": "ok",
                        "project": {
                            "id": "proj-flex",
                            "repo": "git@github.com:gon0801/goncloud-flex.git",
                        },
                    }
                ),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {
                        "data": [
                            {
                                "id": "standalone-1",
                                "projectId": "",
                                "role": "worker",
                                "displayName": "Revisor Opus: Flex gemelos (solo lectura)",
                                "status": "idle",
                                "activity": "idle",
                                "harness": "claude-code",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-23T01:25:30.5994993Z",
                                "createdAt": "2026-11-23T01:07:18.3635676Z",
                                "updatedAt": "2026-11-23T01:25:30.5994993Z",
                            },
                            {
                                "id": "proj-flex-1",
                                "projectId": "proj-flex",
                                "role": "orchestrator",
                                "status": "idle",
                                "activity": "idle",
                                "prs": [],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-23T01:20:00Z",
                                "updatedAt": "2026-11-23T01:20:00Z",
                            },
                            {
                                "id": "proj-flex-2",
                                "projectId": "proj-flex",
                                "role": "worker",
                                "status": "working",
                                "activity": "active",
                                "prs": [{"number": 42}],
                                "isTerminated": False,
                                "lastActivityAt": "2026-11-23T01:24:00Z",
                                "updatedAt": "2026-11-23T01:24:00Z",
                            },
                        ]
                    }
                ),
                ("/bin/ao", "review", "ls", "proj-flex-2", "--json"): _ok(
                    {
                        "reviewerHandleId": "",
                        "reviews": [
                            {
                                "prNumber": 42,
                                "targetSha": "abc12345",
                                "status": "complete",
                                "latestRun": {
                                    "id": "run-42-a",
                                    "sessionId": "proj-flex-2",
                                    "targetSha": "abc12345",
                                    "status": "complete",
                                    "verdict": "approved",
                                    "createdAt": "2026-11-23T01:23:00Z",
                                },
                            }
                        ],
                    }
                ),
                (
                    "/bin/gh",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-flex",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ): _ok(
                    [
                        {
                            "number": 42,
                            "state": "OPEN",
                            "headRefOid": "abc12345",
                            "updatedAt": "2026-11-23T01:22:00Z",
                            "statusCheckRollup": [],
                        }
                    ]
                ),
            }
        )

        outcome = read_foto(machine="gon-pc", runner=runner, ao_bin="/bin/ao", gh_bin="/bin/gh")
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        foto = outcome.foto
        self.assertEqual([s.id for s in foto.sessions], ["proj-flex-1", "proj-flex-2"])

        review_calls = [c for c in runner.calls if len(c) > 2 and c[1] == "review"]
        self.assertEqual(review_calls, [("/bin/ao", "review", "ls", "proj-flex-2", "--json")])
        self.assertEqual(len(foto.reviews), 1)
        self.assertEqual(foto.reviews[0].pr_number, 42)
        self.assertEqual([(pr.project_id, pr.number) for pr in foto.open_prs], [("proj-flex", 42)])
        self.assertEqual(Foto.from_dict(foto.to_dict()), foto)

    def test_an_item_without_a_readable_project_is_ignored_and_never_freezes_a_project(self) -> None:
        # Rewritten in PR2 (B1): this test pinned the whole read aborting. An item
        # with no readable project (or a standalone one, `projectId: ""`) that cannot
        # be read is now ignored with an ITEM gap: nothing to freeze, a drift to tell.
        # A standalone session with no `activity` is read like any other: skipped.
        base_session: dict[str, object] = {
            "id": "standalone-1",
            "projectId": "",
            "role": "worker",
            "status": "idle",
            "activity": "idle",
            "prs": [],
            "isTerminated": False,
            "lastActivityAt": "2026-11-23T01:25:30.5994993Z",
            "updatedAt": "2026-11-23T01:25:30.5994993Z",
        }

        invalid_cases: list[tuple[str, dict[str, object]]] = [
            ("missing_projectId", {k: v for k, v in base_session.items() if k != "projectId"}),
            ("null_projectId", {**base_session, "projectId": None}),
            ("int_projectId", {**base_session, "projectId": 123}),
            ("bool_projectId", {**base_session, "projectId": False}),
            ("whitespace_projectId", {**base_session, "projectId": "   "}),
            ("leading_dash_projectId", {**base_session, "projectId": "-bad"}),
            ("bare_empty_projectId_object", {"projectId": ""}),
            ("standalone_leading_dash_id", {**base_session, "id": "-standalone"}),
            ("standalone_whitespace_id", {**base_session, "id": "   "}),
            ("standalone_invalid_role", {**base_session, "role": "unknown"}),
            ("standalone_invalid_timestamp", {**base_session, "lastActivityAt": "not-a-date"}),
            ("standalone_invalid_prs", {**base_session, "prs": "not-a-list"}),
        ]
        for missing_field in (
            "id",
            "role",
            "status",
            "activity",
            "lastActivityAt",
            "updatedAt",
            "isTerminated",
        ):
            invalid_cases.append(
                (
                    f"standalone_missing_{missing_field}",
                    {k: v for k, v in base_session.items() if k != missing_field},
                )
            )

        for label, bad_item in invalid_cases:
            with self.subTest(case=label):
                runner = FakeRunner(
                    {
                        ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                        ("/bin/ao", "--version"): _ao_version_ok(),
                        ("/bin/ao", "project", "ls", "--json"): _ok({"projects": []}),
                        ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                            {"data": [bad_item]}
                        ),
                    }
                )
                outcome = read_foto(runner=runner, ao_bin="/bin/ao")
                self.assertIsInstance(outcome, FotoOk)
                assert isinstance(outcome, FotoOk)
                self.assertEqual(outcome.foto.sessions, ())
                self.assertEqual(outcome.foto.unread_projects(), frozenset())
                if label == "standalone_missing_activity":
                    self.assertEqual(outcome.foto.gaps, ())
                    continue
                expected_command = "ao session ls -a --include-terminated --json"
                if label == "standalone_invalid_role":
                    expected_command += " role=unknown"
                self.assertEqual(
                    [(g.scope, g.command, g.fault, g.project_ids) for g in outcome.foto.gaps],
                    [(GapScope.ITEM, expected_command, "contract", ())],
                )


class TestCliExitCodes(unittest.TestCase):
    def test_cli_exit_code_0_json_and_human(self) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok({"projects": []}),
                ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                    {"data": []}
                ),
            }
        )
        buf_json = io.StringIO()
        rc = main(
            ["read", "--json", "--machine", "mbp"],
            runner=runner,
            ao_bin="/bin/ao",
            stdout=buf_json,
        )
        self.assertEqual(rc, EXIT_OK)
        parsed = json.loads(buf_json.getvalue())
        self.assertEqual(parsed["machine"], "mbp")
        self.assertEqual(parsed["ao_version"], "0.15.3")

        buf_human = io.StringIO()
        rc_human = main(
            ["read", "--machine", "mbp"],
            runner=runner,
            ao_bin="/bin/ao",
            stdout=buf_human,
        )
        self.assertEqual(rc_human, EXIT_OK)
        self.assertIn("machine=mbp", buf_human.getvalue())

    def test_cli_exit_code_2_daemon_offline(self) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): CmdResult(
                    returncode=1, stdout="", stderr="connection refused"
                )
            }
        )
        buf = io.StringIO()
        rc = main(["read", "--json"], runner=runner, ao_bin="/bin/ao", stdout=buf)
        self.assertEqual(rc, EXIT_DAEMON_OFFLINE)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "daemon_offline")
        self.assertIn("connection refused", payload["reason"])

    def test_cli_exit_code_3_cli_contract_error(self) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): _ok({"unexpected": []}),
            }
        )
        buf = io.StringIO()
        rc = main(["read", "--json"], runner=runner, ao_bin="/bin/ao", stdout=buf)
        self.assertEqual(rc, EXIT_CLI_CONTRACT_ERROR)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "cli_contract_error")
        self.assertEqual(payload["ao_version"], "0.15.3")
        self.assertEqual(payload["command"], "ao project ls --json")

    def test_windows_ctrl_c_exit_code_treated_as_daemon_offline(self) -> None:
        runner = FakeRunner(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): CmdResult(
                    returncode=3221225786, stdout="", stderr=""
                ),
            }
        )
        outcome = read_foto(runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(outcome, DaemonOffline)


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


class TestThePendingReportsRead(unittest.TestCase):
    """A report AO never delivered shows up only in ao.db, read without writing.

    Real values from 2026-11-24 on Gon-PC: three `needs_input` reports for
    `goncloud-orbit-40` with delivery_state `pending`.
    """

    PROJECT = "goncloud-orbit"
    ORCH = "goncloud-orbit-39"
    WORKER = "goncloud-orbit-40"
    REPORT = (
        "rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b",
        "goncloud-orbit-40",
        "goncloud-orbit",
        "needs_input",
        "2026-11-24 17:44:15.6168078 +0000 UTC",
        "pending",
    )

    def _write_db(self, path: Path, rows: list[tuple[str, ...]], *, schema: bool = True) -> None:
        conn = sqlite3.connect(path)
        try:
            if schema:
                conn.execute(
                    "CREATE TABLE reports (id TEXT PRIMARY KEY, session_id TEXT NOT NULL,"
                    " project_id TEXT NOT NULL, state TEXT NOT NULL DEFAULT '',"
                    " note TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',"
                    " created_at TIMESTAMP NOT NULL, delivery_state TEXT NOT NULL DEFAULT 'pending',"
                    " available_at TIMESTAMP NOT NULL)"
                )
                for row in rows:
                    conn.execute(
                        "INSERT INTO reports (id, session_id, project_id, state, note,"
                        " created_at, available_at, delivery_state) VALUES (?,?,?,?,?,?,?,?)",
                        (*row[:4], "nota de prueba", row[4], row[4], row[5]),
                    )
                conn.commit()
        finally:
            conn.close()

    def _responses(self, data_dir: str | None) -> dict[tuple[str, ...], CmdResult]:
        status = _ao_status_ready()
        if data_dir is not None:
            status["dataDir"] = data_dir
        return {
            ("/bin/ao", "status", "--json"): _ok(status),
            ("/bin/ao", "--version"): _ao_version_ok(),
            ("/bin/ao", "project", "ls", "--json"): _ok({"projects": [{"id": self.PROJECT}]}),
            ("/bin/ao", "project", "get", self.PROJECT, "--json"): _ok(
                {"project": {"id": self.PROJECT, "repo": None}}
            ),
            ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                {
                    "data": [
                        {
                            "id": self.ORCH,
                            "projectId": self.PROJECT,
                            "role": "orchestrator",
                            "status": "idle",
                            "activity": "idle",
                            "prs": [],
                            "isTerminated": False,
                            "lastActivityAt": "2026-11-24T17:17:18Z",
                            "updatedAt": "2026-11-24T17:17:18Z",
                        },
                        {
                            "id": self.WORKER,
                            "projectId": self.PROJECT,
                            "role": "worker",
                            "status": "working",
                            "activity": "idle",
                            "prs": [{"number": 755}],
                            "isTerminated": False,
                            "lastActivityAt": "2026-11-24T17:14:45.362816Z",
                            "updatedAt": "2026-11-24T17:14:45.362816Z",
                        },
                    ]
                }
            ),
            ("/bin/ao", "review", "ls", self.WORKER, "--json"): _ok({"reviews": []}),
        }

    def test_it_reads_the_pending_report_with_its_real_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._write_db(Path(td) / "ao.db", [self.REPORT])
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            self.assertIsInstance(outcome, FotoOk)
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.reports_error, None)
            self.assertEqual(len(outcome.foto.pending_reports), 1)
            report = outcome.foto.pending_reports[0]
            self.assertEqual(report.id, self.REPORT[0])
            self.assertEqual(report.session_id, self.WORKER)
            self.assertEqual(report.project_id, self.PROJECT)
            self.assertEqual(report.state, "needs_input")
            self.assertEqual(
                format_utc_timestamp(report.created_at), "2026-11-24T17:44:15.616807Z"
            )

    def test_a_delivered_report_is_not_pending(self) -> None:
        acknowledged = (*self.REPORT[:5], "acknowledged")
        with tempfile.TemporaryDirectory() as td:
            self._write_db(Path(td) / "ao.db", [acknowledged])
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.pending_reports, ())

    def test_a_report_of_an_unknown_session_is_skipped(self) -> None:
        ghost = ("rpt_ghost", "sesion-que-no-existe", self.PROJECT, "needs_input",
                 "2026-11-24 17:44:15.6168078 +0000 UTC", "pending")
        with tempfile.TemporaryDirectory() as td:
            self._write_db(Path(td) / "ao.db", [ghost, self.REPORT])
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            assert isinstance(outcome, FotoOk)
            self.assertEqual([r.id for r in outcome.foto.pending_reports], [self.REPORT[0]])

    def test_no_data_dir_means_no_reports_and_no_error(self) -> None:
        outcome = read_foto(runner=FakeRunner(self._responses(None)), ao_bin="/bin/ao")
        assert isinstance(outcome, FotoOk)
        self.assertEqual(outcome.foto.pending_reports, ())
        self.assertIsNone(outcome.foto.reports_error)

    def test_a_missing_database_is_not_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.pending_reports, ())
            self.assertIsNone(outcome.foto.reports_error)

    def test_an_unreadable_database_degrades_to_an_error_field(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "ao.db").write_bytes(b"this is not a database")
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            self.assertIsInstance(outcome, FotoOk)
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.pending_reports, ())
            self.assertIsNotNone(outcome.foto.reports_error)
            self.assertIn("reportes", str(outcome.foto.reports_error))

    def test_a_database_without_the_reports_table_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._write_db(Path(td) / "ao.db", [], schema=False)
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.pending_reports, ())
            self.assertIsNotNone(outcome.foto.reports_error)

    def test_the_read_never_writes_to_ao(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "ao.db"
            self._write_db(db_path, [self.REPORT])
            before = db_path.read_bytes()
            read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            self.assertEqual(db_path.read_bytes(), before)
            self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["ao.db"])



class TestReviewStatusAndEnumResilience(unittest.TestCase):
    """AO 0.15.7 returns latestRun.status='completed' (past tense) and future
    AO versions may add new enum strings. None of them may abort the tick."""

    def _responses(
        self,
        *,
        review_status: object,
        verdict: str = "approved",
        worker_status: str = "running",
        activity: str = "idle",
        turn_state: str = "completed",
    ) -> dict[tuple[str, ...], CmdResult]:
        return {
            ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
            ("/bin/ao", "--version"): _ok("ao version 0.15.7\n"),
            ("/bin/ao", "project", "ls", "--json"): _ok(
                {"projects": [{"id": "proj-m", "name": "Proj M"}]}
            ),
            ("/bin/ao", "project", "get", "proj-m", "--json"): _ok(
                {"project": {"id": "proj-m", "repo": "https://github.com/org/repo.git"}}
            ),
            ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                {
                    "data": [
                        {
                            "id": "proj-m-1",
                            "projectId": "proj-m",
                            "role": "orchestrator",
                            "status": "idle",
                            "activity": "idle",
                            "isTerminated": False,
                            "lastActivityAt": "2026-11-29T10:02:32Z",
                            "updatedAt": "2026-11-29T10:02:32Z",
                            "prs": [],
                        },
                        {
                            "id": "proj-m-2",
                            "projectId": "proj-m",
                            "role": "worker",
                            "status": worker_status,
                            "activity": activity,
                            "isTerminated": False,
                            "lastActivityAt": "2026-11-29T10:03:26Z",
                            "updatedAt": "2026-11-29T10:03:26Z",
                            "prs": [{"number": 833}],
                        },
                    ]
                }
            ),
            (
                "/bin/ao",
                "session",
                "get",
                "proj-m-1",
                "--transcript",
                "60",
                "--cap",
                "400",
                "--json",
            ): _ok(
                {
                    "id": "proj-m-1",
                    "transcript": {
                        "turns": [
                            {
                                "id": "t-orch-1",
                                "state": "completed",
                                "startedAt": "2026-11-29T10:02:32Z",
                                "completedAt": "2026-11-29T10:03:02Z",
                            }
                        ],
                        "entries": [],
                    },
                }
            ),
            (
                "/bin/ao",
                "session",
                "get",
                "proj-m-2",
                "--transcript",
                "60",
                "--cap",
                "400",
                "--json",
            ): _ok(
                {
                    "id": "proj-m-2",
                    "transcript": {
                        "turns": [
                            {
                                "id": "t-work-1",
                                "state": turn_state,
                                "startedAt": "2026-11-29T10:03:00Z",
                                "completedAt": "2026-11-29T10:03:26Z",
                            }
                        ],
                        "entries": [],
                    },
                }
            ),
            ("/bin/ao", "review", "ls", "proj-m-2", "--json"): _ok(
                {
                    "reviewerHandleId": "",
                    "reviews": [
                        {
                            "prNumber": 833,
                            "targetSha": "f93cb89b75c8b83ee17b2fe042bb9bcddba24969",
                            "status": "ineligible",
                            "latestRun": {
                                "id": "run-833-r3",
                                "sessionId": "proj-m-2",
                                "targetSha": "f93cb89b75c8b83ee17b2fe042bb9bcddba24969",
                                "status": review_status,
                                "verdict": verdict,
                                "createdAt": "2026-11-29T10:01:40.4326934Z",
                            },
                        }
                    ],
                }
            ),
            (
                "/bin/gh",
                "pr",
                "list",
                "--repo",
                "org/repo",
                "--state",
                "open",
                "--limit",
                "200",
                "--json",
                "number,state,headRefOid,updatedAt,statusCheckRollup",
            ): _ok(
                [
                    {
                        "number": 833,
                        "headRefOid": "f93cb89b75c8b83ee17b2fe042bb9bcddba24969",
                        "state": "OPEN",
                        "statusCheckRollup": [
                            {
                                "__typename": "CheckRun",
                                "status": "COMPLETED",
                                "conclusion": "SUCCESS",
                            }
                        ],
                        "updatedAt": "2026-11-29T10:02:00Z",
                    }
                ]
            ),
        }

    def test_ao_0157_review_status_completed_normalizes_to_complete_and_triggers_f2(self) -> None:
        from datetime import datetime, timezone
        from timbre.detector import detect

        now = datetime(2026, 11, 29, 10, 4, 0, tzinfo=timezone.utc)
        outcome = read_foto(
            runner=FakeRunner(self._responses(review_status="completed", verdict="approved")),
            ao_bin="/bin/ao",
            gh_bin="/bin/gh",
            now=lambda: now,
        )
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(len(outcome.foto.reviews), 1)
        self.assertEqual(outcome.foto.reviews[0].status, "complete")
        self.assertEqual(outcome.foto.reviews[0].verdict, "approved")

        detected = detect(outcome.foto).hechos
        kinds = {h.kind for h in detected}
        self.assertIn("F2_pr_approved", kinds)

    def test_unseen_future_review_activity_and_turn_enums_never_abort_tick(self) -> None:
        from datetime import datetime, timezone

        now = datetime(2026, 11, 29, 10, 4, 0, tzinfo=timezone.utc)
        outcome = read_foto(
            runner=FakeRunner(
                self._responses(
                    review_status="timed_out_v2",
                    activity="thinking_v2",
                    turn_state="paused_v2",
                )
            ),
            ao_bin="/bin/ao",
            gh_bin="/bin/gh",
            now=lambda: now,
        )
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(outcome.foto.reviews[0].status, "unknown")
        worker = next(s for s in outcome.foto.sessions if s.id == "proj-m-2")
        self.assertEqual(worker.activity, "unknown")
        self.assertEqual(worker.activity_detail, "thinking_v2")

    def test_non_string_or_empty_review_status_leaves_a_contract_gap_on_its_project(self) -> None:
        # Rewritten in PR2 (B1): still a broken contract, now a gap on the worker's
        # project (with the drift alert keyed by the template) instead of an abort.
        for bad in ("", None, 123):
            with self.subTest(bad=bad):
                outcome = read_foto(
                    runner=FakeRunner(self._responses(review_status=bad)),
                    ao_bin="/bin/ao",
                    gh_bin="/bin/gh",
                )
                self.assertIsInstance(outcome, FotoOk)
                assert isinstance(outcome, FotoOk)
                self.assertEqual(outcome.foto.reviews, ())
                self.assertEqual(
                    [(g.scope, g.command, g.fault, g.detail) for g in outcome.foto.gaps],
                    [(GapScope.PROJECT, "ao review ls <session> --json", "contract",
                      f"review latestRun has invalid 'status': {bad!r}")],
                )
                self.assertEqual(outcome.foto.unread_projects(), frozenset({"proj-m"}))

    def test_valid_sets_match_literal_types(self) -> None:
        from typing import get_args
        from timbre import models

        pairs = [
            (models.SessionRole, models.VALID_SESSION_ROLES),
            (models.ActivityState, models.VALID_ACTIVITY_STATES),
            (models.TurnState, models.VALID_TURN_STATES),
            (models.CiState, models.VALID_CI_STATES),
            (models.ReviewStatus, models.VALID_REVIEW_STATUSES),
            (models.FactKind, models.VALID_FACT_KINDS),
            (models.FactTarget, models.VALID_FACT_TARGETS),
        ]
        for lit, valid_set in pairs:
            self.assertEqual(valid_set, frozenset(get_args(lit)))

if __name__ == "__main__":
    unittest.main()


class TestTheGhPrListLimit(unittest.TestCase):
    """B7: `gh pr list` returns at most 30 PRs unless told otherwise. Timbre asks for 200
    and never reads a full page as "these are all the open PRs"."""

    _GH_ARGS = (
        "/bin/gh",
        "pr",
        "list",
        "--repo",
        "org/repo",
        "--state",
        "open",
        "--limit",
        "200",
        "--json",
        "number,state,headRefOid,updatedAt,statusCheckRollup",
    )

    @staticmethod
    def _pr(number: int) -> dict[str, object]:
        return {
            "number": number,
            "headRefOid": f"{number:040x}",
            "state": "OPEN",
            "statusCheckRollup": [],
            "updatedAt": "2026-11-29T10:02:00Z",
        }

    def _read(self, pr_count: int):
        from datetime import datetime, timezone

        responses = TestReviewStatusAndEnumResilience()._responses(review_status="completed")
        for key in [k for k in responses if k[:3] == ("/bin/gh", "pr", "list")]:
            del responses[key]
        responses[self._GH_ARGS] = _ok([self._pr(n) for n in range(1, pr_count + 1)])
        now = datetime(2026, 11, 29, 10, 4, 0, tzinfo=timezone.utc)
        outcome = read_foto(
            runner=FakeRunner(responses), ao_bin="/bin/ao", gh_bin="/bin/gh", now=lambda: now
        )
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        return outcome.foto

    def test_a_repo_at_the_gh_limit_is_a_gap_not_closed_prs(self) -> None:
        foto = self._read(200)
        self.assertEqual(foto.failed_gh_repos, ("org/repo",))
        self.assertEqual(foto.open_prs, ())
        self.assertEqual(
            foto.gh_errors,
            ("gh pr list returned the limit of 200 PRs for org/repo; treated as unread",),
        )

    def test_a_repo_under_the_limit_reads_every_pr(self) -> None:
        foto = self._read(199)
        self.assertEqual(foto.failed_gh_repos, ())
        self.assertEqual(len(foto.open_prs), 199)
        self.assertEqual(foto.gh_errors, ())


class TestFotoGapsOnDisk(unittest.TestCase):
    """PR2: `Foto.gaps` round-trips, and a Foto saved before it existed still loads."""

    def _foto(self) -> Foto:
        return Foto(
            schema_version=SCHEMA_VERSION,
            machine="machine-test",
            ao_version="0.15.3",
            captured_at=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
            projects=(),
            sessions=(),
            reviews=(),
            open_prs=(),
            gaps=(
                ReadGap(GapScope.PROJECT, "ao review ls <session> --json", "missing",
                        "session sess-2 not found", ("proj-1",), "sess-2"),
                ReadGap(GapScope.ITEM, "ao session ls -a --include-terminated --json role=reviewer",
                        "contract", "unsupported session role 'reviewer'", (), "sess-9"),
            ),
        )

    def test_gaps_round_trip_and_name_the_unread_projects(self) -> None:
        foto = self._foto()
        self.assertEqual(Foto.from_dict(json.loads(json.dumps(foto.to_dict()))), foto)
        self.assertEqual(foto.unread_projects(), frozenset({"proj-1"}))
        self.assertEqual(foto.unreadable_session_ids(), frozenset({"sess-2", "sess-9"}))

    def test_a_foto_saved_before_the_gaps_still_loads(self) -> None:
        old = self._foto().to_dict()
        del old["gaps"]
        loaded = Foto.from_dict(old)
        self.assertEqual(loaded.gaps, ())
        self.assertEqual(loaded.unread_projects(), frozenset())
