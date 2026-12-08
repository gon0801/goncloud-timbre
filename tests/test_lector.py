"""Timestamp and enum parsing, binary resolution, CLI exit codes and Foto gaps."""

from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)
import io
import json
import unittest

from timbre.cli import (
    EXIT_CLI_CONTRACT_ERROR,
    EXIT_DAEMON_OFFLINE,
    EXIT_OK,
    main,
)
from timbre.detector import detect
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
    DaemonOffline,
    Foto,
    FotoOk,
    GapScope,
    ReadGap,
)


from support.lector_fixtures import (
    _ao_status_ready,
    _ao_version_ok,
    _ok,
)
from support.ao_world import AoWorld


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

    def test_resolve_ao_binary_windows_skips_cmd_shim_on_path(self) -> None:
        win_expected = (
            r"C:\Users\Gon\AppData\Local\Programs\agent-orchestrator\resources\daemon\ao.exe"
        )
        resolved = resolve_ao_binary(
            env={"LOCALAPPDATA": r"C:\Users\Gon\AppData\Local"},
            which=lambda _name: r"C:\Users\Gon\.local\bin\ao.CMD",
            platform="win32",
            exists=lambda p: p == win_expected,
        )
        self.assertEqual(resolved, win_expected)

    def test_resolve_skips_shim_for_exe_later_on_path(self) -> None:
        later_exe = r"D:\tools\gh.exe"
        on_path = {"gh": r"C:\shims\gh.bat", "gh.exe": later_exe}
        resolved = resolve_gh_binary(
            env={}, which=on_path.get, platform="win32", exists=lambda _p: False
        )
        self.assertEqual(resolved, later_exe)

    def test_resolve_shim_alone_without_candidate_is_none(self) -> None:
        resolved = resolve_ao_binary(
            env={},
            which={"ao": r"C:\shims\ao.cmd"}.get,
            platform="win32",
            exists=lambda _p: False,
        )
        self.assertIsNone(resolved)

    def test_resolve_exe_query_only_on_windows(self) -> None:
        resolved = resolve_ao_binary(
            env={},
            which={"ao.exe": "/stray/ao.exe"}.get,
            platform="darwin",
            exists=lambda _p: False,
        )
        self.assertIsNone(resolved)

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


class TestCliExitCodes(unittest.TestCase):
    def test_cli_exit_code_0_json_and_human(self) -> None:
        runner = AoWorld(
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
        runner = AoWorld(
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
        runner = AoWorld(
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
        runner = AoWorld(
            {
                ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
                ("/bin/ao", "--version"): _ao_version_ok(),
                ("/bin/ao", "project", "ls", "--json"): CmdResult(
                    returncode=3221225786, stdout="", stderr=""
                ),
            }
        )
        outcome = read_foto(ao_client(runner, "/bin/ao"))
        self.assertIsInstance(outcome, DaemonOffline)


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
            ao_client(AoWorld(self._responses(review_status="completed", verdict="approved")), "/bin/ao"),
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
        runner = AoWorld(
            self._responses(
                review_status="timed_out_v2",
                activity="thinking_v2",
                turn_state="paused_v2",
            )
        )
        outcome = read_foto(
            ao_client(runner, "/bin/ao"),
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
                    ao_client(AoWorld(self._responses(review_status=bad)), "/bin/ao"),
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
            (models.TurnReply, models.VALID_TURN_REPLIES),
            (models.ClosureKind, models.VALID_CLOSURE_KINDS),
            (models.CiState, models.VALID_CI_STATES),
            (models.ReviewStatus, models.VALID_REVIEW_STATUSES),
            (models.FactKind, models.VALID_FACT_KINDS),
            (models.FactTarget, models.VALID_FACT_TARGETS),
        ]
        for lit, valid_set in pairs:
            self.assertEqual(valid_set, frozenset(get_args(lit)))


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
            ao_client(AoWorld(responses), "/bin/ao"),
            gh_bin="/bin/gh",
            now=lambda: now,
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


if __name__ == "__main__":
    unittest.main()
