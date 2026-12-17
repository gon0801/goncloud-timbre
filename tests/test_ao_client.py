"""One AO client and one table of AO failures, seen the same way by every caller."""

from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)
from pathlib import Path
import tempfile
import unittest

from timbre import (
    CmdResult,
    read_foto,
)
from timbre.lector import ao_client
from timbre.ao import (
    AO_READ_TIMEOUT_SECONDS,
    AO_SEND_TIMEOUT_SECONDS,
    TRANSIENT_ITEM_LIMIT,
    AoClient,
    AoError,
    AoFault,
    as_stop,
    classify,
)
from timbre.models import (
    CliContractError,
    DaemonOffline,
    FotoOk,
    GapScope,
    ReadGap,
)
from timbre.rules import (
    check_project_rules,
    sync_project_rules,
)

from support.ao_world import (
    AoWorld,
    WorldFault,
    WorldProject,
    WorldSession,
)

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
        (
            "read_foto",
            lambda world: read_foto(
                ao_client(world, "ao"),
                machine="machine-test",
                gh_bin="gh",
                now=lambda: AT,
            ),
        ),
        ("check_project_rules", lambda world: check_project_rules("proj-1", runner=world, ao_bin="ao")),
        ("sync_project_rules", lambda world: sync_project_rules("proj-1", runner=world, ao_bin="ao")),
    ]


class TestOneClassification(unittest.TestCase):
    def test_every_caller_sees_a_timeout_as_transient(self) -> None:
        stderr = "command timed out after 10.0s: ao project get proj-1 --json"
        self.assertIs(classify(CmdResult(124, "", stderr), item_scoped=True), AoFault.TRANSIENT)
        # The tick's read keeps going without that project (PR2, plan §5 change 2):
        # the timeout is a TRANSIENT gap, no longer the whole tick offline.
        world = _world()
        world.faults.append(WorldFault(prefix=["project", "get"], returncode=124, stderr=stderr))
        outcome = _callers()[0][1](world)
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(
            outcome.foto.gaps,
            (ReadGap(GapScope.PROJECT, "ao project get <project> --json", "transient", stderr,
                     ("proj-1",)),),
        )
        for name, call in _callers()[1:]:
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
            read_foto(ao_client(world, "ao"), machine="machine-test", gh_bin="gh", now=lambda: AT),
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
            # PR2: 429/5xx/"database is locked" are TRANSIENT, read from the text.
            (1, "", "HTTP 502: Bad Gateway", False, AoFault.TRANSIENT),
            (1, "", "HTTP/1.1 503 Service Unavailable", True, AoFault.TRANSIENT),
            (1, "", "Error: 429 Too Many Requests", True, AoFault.TRANSIENT),
            (1, "", "sqlite: database is locked", False, AoFault.TRANSIENT),
            (1, "", "invalid field in sess-512", True, AoFault.CONTRACT),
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
        # A 401/403 on a global read marks nothing, as with AO down (plan §6.1(2)).
        rejected = AoError(AoFault.REJECTED, "ao status --json", "HTTP 401", "ao status --json")
        self.assertEqual(as_stop(rejected, version), DaemonOffline(reason="HTTP 401"))
        self.assertEqual(asked, ["version"] * 3)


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

        # PR2: in the tick's read the broken contract is a gap named by the template,
        # with the project and session it hit (the drift alert names them from there).
        world = _world()
        world.faults.append(WorldFault(prefix=["review", "ls"], returncode=1,
                                       stderr="Error: unknown flag: --json\n"))
        outcome = read_foto(
            ao_client(world, "ao"), machine="machine-test", gh_bin="gh", now=lambda: AT
        )
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual(
            outcome.foto.gaps,
            (ReadGap(GapScope.PROJECT, "ao review ls <session> --json", "contract",
                     "Error: unknown flag: --json", ("proj-1",), "sess-2"),),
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
                outcome = read_foto(
                    ao_client(world, "ao"),
                    machine="machine-test",
                    gh_bin="gh",
                    now=lambda: AT,
                )
                if command[1:3] in (("project", "get"), ("review", "ls")):
                    # A per-project read (PR2): a contract gap on that project.
                    self.assertIsInstance(outcome, FotoOk)
                    assert isinstance(outcome, FotoOk)
                    self.assertEqual([(g.fault, g.project_ids) for g in outcome.foto.gaps],
                                     [("contract", ("proj-1",))])
                else:
                    self.assertIsInstance(outcome, CliContractError)

    def test_the_third_transient_item_read_of_a_tick_is_offline(self) -> None:
        world = _world()
        client = AoClient(world, "ao", 10.0)
        timeout = CmdResult(124, "", "command timed out after 10.0s")
        world.responses[("ao", "review", "ls", "sess-2", "--json")] = timeout
        world.responses[("ao", "status", "--json")] = timeout
        read = lambda **kw: client.read("ao review ls <session> --json", ["sess-2"], **kw)  # noqa: E731
        self.assertIs(read(item_scoped=True).fault, AoFault.TRANSIENT)
        # A global read and an uncounted re-read do not spend the budget.
        self.assertIs(client.read("ao status --json").fault, AoFault.TRANSIENT)
        self.assertIs(read(item_scoped=True, counted=False).fault, AoFault.TRANSIENT)
        self.assertIs(read(item_scoped=True).fault, AoFault.TRANSIENT)
        self.assertEqual(TRANSIENT_ITEM_LIMIT, 3)
        self.assertEqual(
            read(item_scoped=True),
            AoError(AoFault.OFFLINE, "ao review ls <session> --json",
                    "command timed out after 10.0s (3 transient item reads this tick)",
                    "ao review ls sess-2 --json"),
        )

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

    def test_default_ao_timeouts_cover_cpu_load_spikes(self) -> None:
        self.assertGreaterEqual(AO_READ_TIMEOUT_SECONDS, 25.0)
        self.assertGreaterEqual(AO_SEND_TIMEOUT_SECONDS, 25.0)
        seen_timeouts: list[float] = []
        world = _world()

        def spy_runner(cmd: list[str], timeout: float) -> CmdResult:
            seen_timeouts.append(timeout)
            return world(cmd, timeout)

        client = ao_client(spy_runner, "ao")
        assert isinstance(client, AoClient)
        self.assertEqual(client.timeout, AO_READ_TIMEOUT_SECONDS)
        read_foto(client, machine="machine-test", gh_bin="gh", now=lambda: AT)
        self.assertTrue(seen_timeouts)
        self.assertTrue(all(t >= 25.0 for t in seen_timeouts))


if __name__ == "__main__":
    unittest.main()
