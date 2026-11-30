"""read_foto from a live world: the happy path, the cache, drift and partial reads."""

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


if __name__ == "__main__":
    unittest.main()
