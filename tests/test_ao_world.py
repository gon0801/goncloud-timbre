"""The single AO/gh/ao.db/Telegram double answers the way Timbre's readers expect."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

from timbre import CmdResult, FotoOk, TickConfig, read_foto, run_tick
from timbre.lector import ao_client
from timbre.rules import check_project_rules

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldPr, WorldProject, WorldSession  # noqa: E402

AT = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _world(data_dir: Path) -> AoWorld:
    world = AoWorld(data_dir=data_dir)
    world.projects["proj-1"] = WorldProject(id="proj-1", repo="https://github.com/owner/repo-1",
                                            worker_model="deepseek/deepseek-chat")
    world.sessions["sess-1"] = WorldSession(id="sess-1", project_id="proj-1", role="orchestrator",
                                            activity="idle", last_activity_at="2026-11-29T11:00:00Z",
                                            updated_at="2026-11-29T11:00:00Z")
    worker = WorldSession(id="sess-2", project_id="proj-1", role="worker", activity="idle",
                          last_activity_at="2026-11-29T11:50:00Z", updated_at="2026-11-29T11:50:00Z",
                          prs=[7])
    for n in range(1, 4):
        worker.turns.append({"id": f"turn-{n}", "state": "completed", "requestedAt": f"2026-11-29T11:0{n}:00Z",
                             "startedAt": f"2026-11-29T11:0{n}:00Z", "completedAt": f"2026-11-29T11:0{n}:30Z"})
        worker.entries.append({"sequence": n, "createdAt": f"2026-11-29T11:0{n}:30Z", "turnId": f"turn-{n}",
                               "role": "assistant", "kind": "message", "summary": f"paso {n}"})
    world.sessions["sess-2"] = worker
    world.prs.append(WorldPr(repo="owner/repo-1", number=7, head_sha="sha-1", ci="passing",
                             updated_at="2026-11-29T11:40:00Z"))
    return world


class TestAoWorld(unittest.TestCase):
    def test_read_foto_sees_sessions_turns_prs_and_stored_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            world = _world(Path(tmp) / "ao")
            world.add_report(report_id="rpt-1", session_id="sess-2", project_id="proj-1", state="done",
                             created_at="2026-11-29T11:55:00Z")
            outcome = read_foto(ao_client(world, "ao"), machine="machine-test", gh_bin="gh", now=lambda: AT)
        self.assertIsInstance(outcome, FotoOk)
        foto = outcome.foto
        worker = next(s for s in foto.sessions if s.id == "sess-2")
        # A narrow window shows the last two turns only: the newest finished one is turn-3.
        self.assertEqual(worker.last_turn.id, "turn-3")
        self.assertEqual([(p.number, p.ci_state) for p in foto.open_prs], [(7, "passing")])
        self.assertEqual([(r.id, r.state) for r in foto.pending_reports], [("rpt-1", "done")])
        self.assertIsNone(foto.reports_error)

    def test_gh_stops_at_the_limit_it_was_given(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            world = _world(Path(tmp) / "ao")
            world.prs.extend(WorldPr(repo="owner/repo-1", number=100 + i, head_sha=f"sha-{i}", ci="none",
                                     updated_at="2026-11-29T11:00:00Z") for i in range(40))
            base = ["gh", "pr", "list", "--repo", "owner/repo-1", "--state", "open"]
            fields = ["--json", "number,state,headRefOid,updatedAt,statusCheckRollup"]
            default = world([*base, *fields], 10)
            limited = world([*base, "--limit", "200", *fields], 10)
        self.assertEqual(len(__import__("json").loads(default.stdout)), 30)
        self.assertEqual(len(__import__("json").loads(limited.stdout)), 41)

    def test_a_lost_send_is_found_by_recover_and_a_failed_one_is_not(self) -> None:
        world = _world(Path(tempfile.mkdtemp()) / "ao")
        world.send_outcomes = ["lost", "fail"]
        send = ["ao", "send", "--session", "sess-1", "--steer", "--client-message-id"]
        self.assertEqual(world([*send, "cid-1", "--message", "[TIMBRE] a"], 10).returncode, 1)
        self.assertEqual(world([*send, "cid-2", "--message", "[TIMBRE] b"], 10).returncode, 1)
        self.assertEqual(world([*send, "cid-1", "--recover-only"], 10).returncode, 0)
        missing = world([*send, "cid-2", "--recover-only"], 10)
        self.assertEqual((missing.returncode, missing.stderr), (1, "client-message-id not found"))
        self.assertEqual(world.violations, [])

    def test_a_send_to_a_worker_or_a_forbidden_subcommand_is_a_violation(self) -> None:
        world = _world(Path(tempfile.mkdtemp()) / "ao")
        world(["ao", "send", "--session", "sess-2", "--steer", "--client-message-id", "c", "--message", "x"], 10)
        world(["ao", "spawn", "proj-1"], 10)
        self.assertEqual(world.violations, ["send to a session that is not a live orchestrator: sess-2",
                                            "forbidden subcommand: spawn"])

    def test_exact_responses_win_and_rules_persist_across_set_config(self) -> None:
        world = _world(Path(tempfile.mkdtemp()) / "ao")
        world.responses[("ao", "--version")] = CmdResult(0, "ao version 9.9.9\n", "")
        self.assertEqual(world(["ao", "--version"], 10).stdout, "ao version 9.9.9\n")
        world(["ao", "project", "set-config", "proj-1", "--orchestrator-rules", "uno", "--agent-rules", "dos",
               "--json"], 10)
        self.assertEqual((world.projects["proj-1"].orchestrator_rules, world.projects["proj-1"].agent_rules),
                         ("uno", "dos"))
        result = check_project_rules("proj-1", runner=world, ao_bin="ao")
        self.assertEqual(result.project_id, "proj-1")

    def test_a_world_written_to_disk_answers_the_same_after_loading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            world = _world(Path(tmp) / "ao")
            world.send_outcomes = ["fail"]
            world.telegram_failing = True
            path = Path(tmp) / "world.json"
            world.save(path)
            again = AoWorld.load(path)
            self.assertEqual(again.to_dict(), world.to_dict())
            cmd = ["ao", "session", "get", "sess-2", "--transcript", "60", "--cap", "400", "--json"]
            self.assertEqual(again(cmd, 10), world(cmd, 10))

    def test_run_tick_with_the_double_wakes_the_coordinator_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            world = _world(Path(tmp) / "ao")
            first = run_tick(state_dir=Path(tmp) / "state", machine="machine-test", runner=world,
                             notifier=world.notifier, ao_bin="ao", gh_bin="gh", config=TickConfig(),
                             now=lambda: AT)
            second = run_tick(state_dir=Path(tmp) / "state", machine="machine-test", runner=world,
                              notifier=world.notifier, ao_bin="ao", gh_bin="gh", config=TickConfig(),
                              now=lambda: AT)
        self.assertEqual((first.status, second.status), ("ok", "ok"))
        self.assertEqual(len(world.sends), 1)
        self.assertIn("F1_worker_idle (proj-1)", world.sends[0][-1])
        self.assertEqual(world.violations, [])


if __name__ == "__main__":
    unittest.main()
