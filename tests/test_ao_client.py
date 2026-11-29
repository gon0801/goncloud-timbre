"""One AO client and one table of AO failures, seen the same way by every caller."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

from timbre import CmdResult, read_foto
from timbre.ao import AoClient, AoError, AoFault, as_stop, classify
from timbre.models import CliContractError, DaemonOffline
from timbre.rules import check_project_rules, sync_project_rules

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldFault, WorldProject, WorldSession  # noqa: E402

AT = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _world() -> AoWorld:
    world = AoWorld(data_dir=Path(tempfile.mkdtemp()) / "ao")
    world.projects["proj-1"] = WorldProject(id="proj-1", repo="https://github.com/owner/repo-1")
    world.sessions["sess-1"] = WorldSession(
        id="sess-1", project_id="proj-1", role="orchestrator", activity="idle",
        last_activity_at="2026-11-29T11:00:00Z", updated_at="2026-11-29T11:00:00Z",
    )
    world.sessions["sess-2"] = WorldSession(
        id="sess-2", project_id="proj-1", role="worker", activity="idle",
        last_activity_at="2026-11-29T11:50:00Z", updated_at="2026-11-29T11:50:00Z",
    )
    return world


def _callers() -> list[tuple[str, object]]:
    return [
        ("read_foto", lambda world: read_foto(machine="machine-test", runner=world, ao_bin="ao",
                                              gh_bin="gh", now=lambda: AT)),
        ("check_project_rules", lambda world: check_project_rules("proj-1", runner=world, ao_bin="ao")),
        ("sync_project_rules", lambda world: sync_project_rules("proj-1", runner=world, ao_bin="ao")),
    ]


class TestOneClassification(unittest.TestCase):
    def test_every_caller_sees_a_timeout_as_transient(self) -> None:
        stderr = "command timed out after 10.0s: ao project get proj-1 --json"
        self.assertIs(classify(CmdResult(124, "", stderr), item_scoped=True), AoFault.TRANSIENT)
        for name, call in _callers():
            with self.subTest(caller=name):
                world = _world()
                world.faults.append(WorldFault(prefix=["project", "get"], returncode=124, stderr=stderr))
                self.assertEqual(call(world), DaemonOffline(reason=stderr))

    def test_a_binary_that_cannot_run_is_offline_on_every_command(self) -> None:
        # rc 126 (the binary could not be executed) used to be a contract error on any
        # command other than `ao status`.
        stderr = "os error executing ao: [Errno 13] Permission denied"
        world = _world()
        world.faults.append(WorldFault(prefix=["review", "ls"], returncode=126, stderr=stderr))
        self.assertEqual(
            read_foto(machine="machine-test", runner=world, ao_bin="ao", gh_bin="gh", now=lambda: AT),
            DaemonOffline(reason=stderr),
        )
        for name, call in _callers()[1:]:
            with self.subTest(caller=name):
                world = _world()
                world.faults.append(WorldFault(prefix=["project", "get"], returncode=126, stderr=stderr))
                self.assertEqual(call(world), DaemonOffline(reason=stderr))

    def test_the_table(self) -> None:
        rows = [
            # returncode, stdout, stderr, item_scoped, fault
            (0, '{"state": "ready"}', "", False, None),
            (0, "", "warning: slow", True, None),
            (124, "", "command timed out after 10.0s: ao status --json", False, AoFault.TRANSIENT),
            (124, "", "session not found", True, AoFault.TRANSIENT),
            (3221225786, "", "", False, AoFault.TRANSIENT),
            (-1073741510, "", "", True, AoFault.TRANSIENT),
            (126, "", "os error executing ao: [Errno 13] Permission denied", True, AoFault.OFFLINE),
            (127, "", "executable not found: ao", False, AoFault.OFFLINE),
            (1, "", "connection refused", False, AoFault.OFFLINE),
            (1, "", "Error: daemon is not running", True, AoFault.OFFLINE),
            (1, "daemon not reachable", "", False, AoFault.OFFLINE),
            (1, "", "dial tcp: connectex: No connection could be made", True, AoFault.OFFLINE),
            (1, "", "session not found: sess-9", True, AoFault.MISSING),
            (1, "", "session not found: sess-9", False, AoFault.CONTRACT),
            (1, "", "HTTP 403: Forbidden", True, AoFault.REJECTED),
            (1, "", "401 Unauthorized", False, AoFault.REJECTED),
            (1, "", "permission denied for project proj-1", False, AoFault.REJECTED),
            (1, "", "Error: unknown flag: --cap", True, AoFault.CONTRACT),
            (1, "", "HTTP 502: Bad Gateway", False, AoFault.CONTRACT),
            (2, "", "", False, AoFault.CONTRACT),
        ]
        for rc, out, err, item_scoped, fault in rows:
            with self.subTest(rc=rc, stderr=err, stdout=out, item_scoped=item_scoped):
                self.assertIs(classify(CmdResult(rc, out, err), item_scoped=item_scoped), fault)

    def test_each_fault_stops_the_read_as_before(self) -> None:
        asked: list[str] = []

        def version() -> str:
            asked.append("version")
            return "0.15.3"

        def err(fault: AoFault) -> AoError:
            return AoError(fault, "ao review ls <session> --json", "boom", "ao review ls sess-2 --json")

        for fault in (AoFault.OFFLINE, AoFault.TRANSIENT):
            with self.subTest(fault=fault):
                self.assertEqual(as_stop(err(fault), version), DaemonOffline(reason="boom"))
        self.assertEqual(asked, [])
        for fault in (AoFault.MISSING, AoFault.REJECTED, AoFault.CONTRACT):
            with self.subTest(fault=fault):
                self.assertEqual(
                    as_stop(err(fault), version, project_id="proj-1", session_id="sess-2"),
                    CliContractError(ao_version="0.15.3", command="ao review ls sess-2 --json",
                                     detail="boom", project_id="proj-1", session_id="sess-2"),
                )


class TestAoClient(unittest.TestCase):
    def test_an_error_names_the_template_and_the_alert_keeps_the_rendered_command(self) -> None:
        world = _world()
        world.faults.append(WorldFault(prefix=["review", "ls"], returncode=1,
                                       stderr="Error: unknown flag: --json\n"))
        client = AoClient(world, "ao", 10.0)
        self.assertEqual(
            client.read("ao review ls <session> --json", ["sess-2"], item_scoped=True),
            AoError(AoFault.CONTRACT, "ao review ls <session> --json", "Error: unknown flag: --json",
                    "ao review ls sess-2 --json"),
        )

        world = _world()
        world.faults.append(WorldFault(prefix=["review", "ls"], returncode=1,
                                       stderr="Error: unknown flag: --json\n"))
        self.assertEqual(
            read_foto(machine="machine-test", runner=world, ao_bin="ao", gh_bin="gh", now=lambda: AT),
            CliContractError(ao_version="0.15.3", command="ao review ls sess-2 --json",
                             detail="Error: unknown flag: --json", project_id="proj-1",
                             session_id="sess-2"),
        )

    def test_read_decodes_json_and_rejects_a_non_object_when_asked(self) -> None:
        world = _world()
        client = AoClient(world, "ao", 10.0)
        self.assertEqual(client.read("ao project ls --json"), {"projects": [{"id": "proj-1"}]})
        world.responses[("ao", "status", "--json")] = CmdResult(0, "[]", "")
        self.assertEqual(
            client.read("ao status --json", want_object=True),
            AoError(AoFault.CONTRACT, "ao status --json", "status payload is not a JSON object",
                    "ao status --json"),
        )
        world.responses[("ao", "status", "--json")] = CmdResult(0, "{", "")
        broken = client.read("ao status --json", want_object=True)
        self.assertIsInstance(broken, AoError)
        assert isinstance(broken, AoError)
        self.assertEqual((broken.fault, broken.detail[:15]), (AoFault.CONTRACT, "malformed JSON:"))

    def test_a_json_answer_with_a_byte_order_mark_still_decodes(self) -> None:
        world = _world()
        client = AoClient(world, "ao", 10.0)
        world.responses[("ao", "project", "ls", "--json")] = CmdResult(
            0, "\ufeff" + '{"projects": [{"id": "proj-1"}]}', ""
        )
        self.assertEqual(client.read("ao project ls --json"), {"projects": [{"id": "proj-1"}]})

    def test_every_read_that_needs_an_object_reports_a_non_object_as_contract(self) -> None:
        commands = (
            ("ao", "status", "--json"),
            ("ao", "project", "ls", "--json"),
            ("ao", "project", "get", "proj-1", "--json"),
            ("ao", "session", "ls", "-a", "--include-terminated", "--json"),
            ("ao", "review", "ls", "sess-2", "--json"),
        )
        for command in commands:
            with self.subTest(command=" ".join(command)):
                world = _world()
                world.responses[command] = CmdResult(0, "[]", "")
                outcome = read_foto(machine="machine-test", runner=world, ao_bin="ao",
                                    gh_bin="gh", now=lambda: AT)
                self.assertIsInstance(outcome, CliContractError)

    def test_the_version_is_read_once_with_the_semver_of_the_reader(self) -> None:
        world = _world()
        world.responses[("ao", "--version")] = CmdResult(
            0, "ao version 0.15.3-rc.1 commit dec37bc9941e built 2026-11-16T15:58:11Z\n", "")
        client = AoClient(world, "ao", 10.0)
        self.assertEqual((client.version, client.version), ("0.15.3-rc.1", "0.15.3-rc.1"))
        self.assertEqual(world.calls.count(["ao", "--version"]), 1)

    def test_an_offline_daemon_never_asks_the_version(self) -> None:
        world = _world()
        world.daemon_offline = True
        for name, call in _callers():
            with self.subTest(caller=name):
                world.calls.clear()
                self.assertEqual(call(world), DaemonOffline(reason="connection refused: daemon is not running"))
                self.assertNotIn(["ao", "--version"], world.calls)


if __name__ == "__main__":
    unittest.main()
