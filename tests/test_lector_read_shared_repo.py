"""read_foto when several projects share a repo, and a terrible item blinds no one."""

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
    ao_client,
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
        outcome = read_foto(ao_client(runner, "/bin/ao"), gh_bin="/bin/gh")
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
            ao_client(runner, "/bin/ao"),
            gh_bin="/bin/gh",
            now=lambda: captured,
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
            ao_client(runner_active, "/bin/ao"),
            gh_bin="/bin/gh",
            now=lambda: captured,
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
            ao_client(runner_idle, "/bin/ao"),
            gh_bin="/bin/gh",
            now=lambda: captured,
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
            ao_client(runner, "/bin/ao"),
            gh_bin="/bin/gh",
            now=lambda: captured,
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
                    ao_client(FakeRunner(responses), "/bin/ao"),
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

        outcome = read_foto(ao_client(runner, "/bin/ao"), machine="gon-pc", gh_bin="/bin/gh")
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
                outcome = read_foto(ao_client(runner, "/bin/ao"))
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


if __name__ == "__main__":
    unittest.main()
