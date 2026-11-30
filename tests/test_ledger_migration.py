"""The migration order, the emergency rollback to PR4 and the export-v1 CLI."""

from __future__ import annotations

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest import mock

from timbre import keys
from timbre.ledger import Baseline, Ledger
from timbre.models import format_utc_timestamp
from timbre.store import OsLock, atomic_write_json

import sys

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldFault, WorldProject, WorldPr, WorldSession  # noqa: E402,F401
from support.ledger_fixtures import *  # noqa: E402,F401,F403


class TestTheMigrationOrder(unittest.TestCase):
    def test_a_pending_f1_covered_by_the_v1_top_level_map_is_not_recovered(self) -> None:
        spell = "2026-11-29T11:50:00Z"
        f1_key = keys.f1("proj-1", "worker-1", spell)
        state = {
            "version": 1,
            "sent_keys": {
                "f9:proj-1:worker-1": {
                    "status": "sent",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "target": "orchestrator",
                    "kind": "F9_worker_new",
                },
                f1_key: {
                    "status": "pending_send",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "client_message_id": "a" * 24,
                    "orch_id": "orch-1",
                    "covered_idle": {},
                },
                "f7:proj-1:worker-1:turn-1": {
                    "status": "sent",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "target": "orchestrator",
                    "kind": "F7_turn_cut",
                    "client_message_id": "b" * 24,
                },
            },
            "covered_idle": {"worker-1": spell},
        }
        foto = _foto_payload(sessions=[("proj-1", "worker-1")])
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            atomic_write_json(state_dir / "last_foto.json", foto)
            world = _world()

            report = _run(state_dir, world, T0)

            self.assertEqual(report.status, "ok")
            self.assertEqual(world.sends, [], "the covered F1 must not be recovered or resent")
            self.assertNotIn(
                "recover_error", [a.get("event") for a in report.actions]
            )
            ledger = Ledger.load(state_dir / "state.json")
            self.assertTrue(ledger.marks.delivered(f1_key))
            exported, _ = ledger.export_v1()
            self.assertEqual(exported["covered_idle"], {"worker-1": spell})
            self.assertEqual(exported["sent_keys"][f1_key]["status"], "pending_send")

    def test_a_failed_remigration_telegram_is_queued_and_retried(self) -> None:
        state, foto = _pending_edge_setup()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            atomic_write_json(state_dir / "last_foto.json", foto)
            backups = state_dir / "respaldos"
            backups.mkdir()
            (backups / "last_foto.v1.20260101T000000Z.json").write_text("{}", encoding="utf-8")
            world = _world()
            world.telegram_failing = True

            first = _run(state_dir, world, T0)

            self.assertEqual(first.status, "ok")
            self.assertEqual(json.loads((state_dir / "state.json").read_text())["version"], 2)
            self.assertEqual(len(world.telegrams), 1)
            remigrated = [a for a in first.actions if a["event"] == "remigrated_v1"]
            self.assertEqual(len(remigrated), 1)
            self.assertTrue(remigrated[0]["queued"])
            alert_key = remigrated[0]["fact_key"]
            queued = json.loads((state_dir / "state.json").read_text())["pending_david_alerts"]
            self.assertIn(alert_key, [item["fact_key"] for item in queued])

            world.telegram_failing = False
            second = _run(state_dir, world, T0 + timedelta(minutes=1))

            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.telegrams), 2)
            self.assertIn("versión 1", world.telegrams[1])
            self.assertEqual(
                json.loads((state_dir / "state.json").read_text())["pending_david_alerts"], []
            )
            self.assertTrue(Ledger.load(state_dir / "state.json").marks.delivered(alert_key))

            third = _run(state_dir, world, T0 + timedelta(minutes=2))
            self.assertEqual(third.status, "ok")
            self.assertEqual(len(world.telegrams), 2)

    def test_a_first_tick_that_does_not_save_loses_no_pending_edge(self) -> None:
        state, foto = _pending_edge_setup()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            atomic_write_json(state_dir / "last_foto.json", foto)

            world = AoWorld()
            world.projects["proj-1"] = WorldProject(id="proj-1", repo="git@github.com:owner/repo-1.git")
            world.sessions["orch-1"] = WorldSession(
                id="orch-1", project_id="proj-1", role="orchestrator", activity="idle",
                last_activity_at="2026-11-29T12:10:00Z", updated_at="2026-11-29T12:10:00Z",
            )
            world.sessions["worker-1"] = WorldSession(
                id="worker-1", project_id="proj-1", role="worker", status="pr_open",
                activity="idle", last_activity_at="2026-11-29T11:50:00Z",
                updated_at="2026-11-29T11:50:00Z", prs=[10],
            )
            world.prs.append(WorldPr("owner/repo-1", 10, "sha10", "pending", "2026-11-29T12:00:00Z"))
            world.daemon_offline = True

            first = _run(state_dir, world, T0)
            self.assertEqual(first.status, "daemon_offline")
            self.assertEqual(json.loads((state_dir / "state.json").read_text())["version"], 1)
            self.assertTrue((state_dir / "last_foto.json").is_file())
            self.assertFalse((state_dir / "respaldos").exists())

            # Tick 2 is healthy: the new worker and the CI edge both sound once.
            world.daemon_offline = False
            world.sessions["worker-2"] = WorldSession(
                id="worker-2", project_id="proj-1", role="worker", activity="active",
                last_activity_at="2026-11-29T12:11:00Z", updated_at="2026-11-29T12:11:00Z",
            )
            world.prs[0] = WorldPr("owner/repo-1", 10, "sha10", "passing", "2026-11-29T12:11:00Z")
            second = _run(state_dir, world, T0 + timedelta(minutes=1))

            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.sends), 2)
            self.assertTrue((state_dir / "respaldos").is_dir())
            self.assertTrue(list((state_dir / "respaldos").glob("state.v1.*.json")))
            self.assertTrue(list((state_dir / "respaldos").glob("last_foto.v1.*.json")))
            self.assertFalse((state_dir / "last_foto.json").exists())
            saved = json.loads((state_dir / "state.json").read_text())
            self.assertEqual(saved["version"], 2)
            self.assertEqual(
                saved["sent_keys"][keys.f9("proj-1", "worker-2")]["status"], "sent"
            )

            third = _run(state_dir, world, T0 + timedelta(minutes=2))
            self.assertEqual(third.status, "ok")
            self.assertEqual(len(world.sends), 2)

    def test_a_failed_first_write_leaves_last_foto_where_it_was(self) -> None:
        state, foto = _pending_edge_setup()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            atomic_write_json(state_dir / "last_foto.json", foto)
            world = _world()

            def fail_once(path, payload):
                raise OSError("disk full")

            with mock.patch("timbre.ledger.atomic_write_json", side_effect=fail_once):
                with self.assertRaises(OSError):
                    _run(state_dir, world)

            self.assertTrue((state_dir / "last_foto.json").is_file())
            self.assertEqual(json.loads((state_dir / "state.json").read_text())["version"], 1)

            report = _run(state_dir, world, T0 + timedelta(minutes=1))
            self.assertEqual(report.status, "ok")
            self.assertTrue(list((state_dir / "respaldos").glob("last_foto.v1.*.json")))
            self.assertFalse((state_dir / "last_foto.json").exists())
            self.assertEqual(json.loads((state_dir / "state.json").read_text())["version"], 2)

    def test_a_v2_load_with_a_residual_last_foto_moves_it_only_on_a_real_tick(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            ledger = Ledger()
            ledger.baseline = Baseline(sessions=frozenset({("proj-1", "worker-1")}))
            atomic_write_json(state_dir / "state.json", ledger.to_dict())
            atomic_write_json(
                state_dir / "last_foto.json",
                _foto_payload(sessions=[("proj-1", "worker-1")]),
            )
            world = _world()

            import timbre

            dry = timbre.run_tick(
                state_dir=state_dir, machine="machine-test", runner=world,
                notifier=world.notifier, ao_bin="ao", gh_bin="gh",
                config=timbre.TickConfig(dry_run=True), now=lambda: T0,
            )
            self.assertEqual(dry.status, "ok")
            self.assertTrue((state_dir / "last_foto.json").is_file())
            self.assertFalse((state_dir / "respaldos").exists())

            report = _run(state_dir, world, T0 + timedelta(minutes=1))
            self.assertEqual(report.status, "ok")
            self.assertFalse((state_dir / "last_foto.json").exists())
            self.assertTrue(list((state_dir / "respaldos").glob("last_foto.v1.*.json")))

    def test_a_v1_state_after_a_migration_is_remigrated_and_sounds_once(self) -> None:
        state, foto = _pending_edge_setup()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            atomic_write_json(state_dir / "last_foto.json", foto)
            backups = state_dir / "respaldos"
            backups.mkdir()
            (backups / "last_foto.v1.20260101T000000Z.json").write_text("{}", encoding="utf-8")

            ledger = Ledger.load(state_dir / "state.json")
            self.assertTrue(ledger.remigrated_v1)

            world = _world()
            report = _run(state_dir, world, T0)
            self.assertEqual(report.status, "ok")
            remigrated = [a for a in report.actions if a["event"] == "remigrated_v1"]
            self.assertEqual(len(remigrated), 1)
            self.assertEqual(len(world.telegrams), 1)
            self.assertIn("versión 1", world.telegrams[0])

    def test_a_v1_state_still_sounds_when_the_same_tick_breaks_its_contract(self) -> None:
        # The tick's first write turns the v1 state into v2 and takes the evidence with
        # it, so the rollback warning is decided and sent before AO is read.
        state, foto = _pending_edge_setup()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            atomic_write_json(state_dir / "last_foto.json", foto)
            backups = state_dir / "respaldos"
            backups.mkdir()
            (backups / "last_foto.v1.20260101T000000Z.json").write_text("{}", encoding="utf-8")

            world = _world()
            world.faults.append(
                WorldFault(prefix=["project", "ls"], returncode=0, stdout='{"projects": 3}')
            )
            report = _run(state_dir, world, T0)
            self.assertEqual(report.status, "cli_contract_error")
            self.assertEqual(len(world.telegrams), 2)
            self.assertIn("versión 1", world.telegrams[0])
            self.assertIn("Contrato roto", world.telegrams[1])
            self.assertEqual(
                [a["event"] for a in report.actions if a["event"] == "remigrated_v1"],
                ["remigrated_v1"],
            )

    def test_a_state_v1_backup_alone_is_not_a_remigration(self) -> None:
        state, foto = _pending_edge_setup()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            atomic_write_json(state_dir / "last_foto.json", foto)
            backups = state_dir / "respaldos"
            backups.mkdir()
            (backups / "state.v1.20260101T000000Z.json").write_text("{}", encoding="utf-8")
            self.assertFalse(Ledger.load(state_dir / "state.json").remigrated_v1)


class TestTheEmergencyRollbackToPr4(unittest.TestCase):
    """A checkout of `a5235b0` without `export-v1` must not resend or recover an F1.

    The v2 file keeps the `covered_idle` compatibility fields for exactly this: PR4
    drops `spoken_for`, so it only knows a coverage through `covered_idle`.
    """

    def test_a_pending_f1_a_cut_already_covered_is_not_recovered_by_pr4(self) -> None:
        spell = "2026-11-29T11:50:00Z"
        f1_key = keys.f1("proj-1", "worker-1", spell)
        state = {
            "version": 1,
            "sent_keys": {
                keys.f9("proj-1", "worker-1"): {
                    "status": "sent",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "target": "orchestrator",
                    "kind": "F9_worker_new",
                },
                f1_key: {
                    "status": "pending_send",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "client_message_id": "a" * 24,
                    "orch_id": "orch-1",
                    "covered_idle": {},
                },
                "f7:proj-1:worker-1:turn-1": {
                    "status": "sent",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "target": "orchestrator",
                    "kind": "F7_turn_cut",
                    "client_message_id": "b" * 24,
                },
            },
            "covered_idle": {"worker-1": spell},
        }
        foto = _foto_payload(sessions=[("proj-1", "worker-1")])
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            atomic_write_json(state_dir / "last_foto.json", foto)
            world = _world()

            report = _run(state_dir, world, T0)

            self.assertEqual(report.status, "ok")
            self.assertEqual(world.sends, [])
            saved = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 2)
            # The mark itself stays pending, as v2 stored it; the coverage is what
            # PR4 needs to leave it alone, and `spoken_for` alone is not enough.
            self.assertEqual(saved["sent_keys"][f1_key]["status"], "pending_send")
            pr4 = _Pr4State(saved)
            self.assertEqual(pr4.covered_spell("worker-1"), spell)
            self.assertEqual(pr4.action("proj-1", "worker-1", spell), "skip")

    def test_a_pending_cut_keeps_what_pr4_needs_to_finish_recovering_it(self) -> None:
        spell = "2026-11-29T09:50:00Z"
        f7_key = "f7:proj-1:worker-1:turn-1"
        state = {
            "version": 1,
            "sent_keys": {
                f7_key: {
                    "status": "pending_send",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "client_message_id": "b" * 24,
                    "orch_id": "orch-1",
                    "covered_idle": {"worker-1": spell},
                },
            },
        }
        foto = _foto_payload(sessions=[("proj-1", "worker-1")])
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            atomic_write_json(state_dir / "last_foto.json", foto)
            ledger = Ledger.load(state_dir / "state.json")
            mark = ledger.marks.get(f7_key)
            self.assertIsNotNone(mark)
            self.assertEqual(mark.spoken_for, (keys.f1("proj-1", "worker-1", spell),))

            ledger.save(state_dir / "state.json")

            saved = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 2)
            self.assertEqual(saved["sent_keys"][f7_key]["status"], "pending_send")
            pr4 = _Pr4State(saved)
            self.assertEqual(pr4.marks[f7_key]["covered_idle"], {"worker-1": spell})
            # The recovery confirms: PR4 records the spells the notice spoke for, and
            # the F1 of that spell is covered instead of going out again.
            recorded = pr4.recover(f7_key)
            self.assertEqual(recorded, {"worker-1": spell})
            self.assertEqual(pr4.covered_spell("worker-1"), spell)
            self.assertEqual(pr4.action("proj-1", "worker-1", spell), "skip")


class TestExportV1Cli(unittest.TestCase):
    def test_export_v1_refuses_while_a_tick_holds_the_lock(self) -> None:
        import io

        from timbre.cli import main

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", {"version": 1})
            lock = OsLock(state_dir / "timbre.tick.lock")
            self.assertTrue(lock.acquire())
            try:
                out = io.StringIO()
                code = main(
                    ["state", "export-v1", "--state-dir", str(state_dir), "--json"],
                    stdout=out,
                )
            finally:
                lock.release()
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out.getvalue())["status"], "busy")

    def test_export_v1_writes_both_files_under_the_lock(self) -> None:
        import io

        from timbre.cli import main

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            ledger = Ledger()
            ledger.baseline = Baseline(sessions=frozenset({("proj-1", "worker-1")}))
            atomic_write_json(state_dir / "state.json", ledger.to_dict())
            out = io.StringIO()
            code = main(
                ["state", "export-v1", "--state-dir", str(state_dir), "--json"],
                stdout=out,
            )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads((state_dir / "state.json").read_text())["version"], 1)
            self.assertTrue((state_dir / "last_foto.json").is_file())
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["version"], 1)

    def test_a_failed_export_keeps_the_v2_state_and_a_retry_restores_both_files(self) -> None:
        import io

        from timbre.cli import main
        from timbre.ledger import atomic_write_json as real_write

        for failing in ("last_foto.json", "state.json"):
            with self.subTest(failing=failing), tempfile.TemporaryDirectory() as td:
                state_dir = Path(td)
                ledger = Ledger()
                ledger.baseline = Baseline(
                    sessions=frozenset({("proj-1", "worker-1")}),
                    pr_ci={("proj-1", 10): "pending"},
                )
                atomic_write_json(state_dir / "state.json", ledger.to_dict())

                def fail_on_target(path, payload):
                    if Path(path).name == failing:
                        raise OSError("disk full")
                    return real_write(path, payload)

                with mock.patch("timbre.cli.atomic_write_json", side_effect=fail_on_target):
                    with self.assertRaises(OSError):
                        main(
                            ["state", "export-v1", "--state-dir", str(state_dir), "--json"],
                            stdout=io.StringIO(),
                        )

                # The v2 file and its baseline are untouched, so nothing is lost.
                saved = json.loads((state_dir / "state.json").read_text())
                self.assertEqual(saved["version"], 2)
                self.assertEqual(saved["baseline"]["sessions"], [["proj-1", "worker-1"]])
                self.assertEqual(saved["baseline"]["pr_ci"], [["proj-1", 10, "pending"]])

                out = io.StringIO()
                code = main(
                    ["state", "export-v1", "--state-dir", str(state_dir), "--json"],
                    stdout=out,
                )

                self.assertEqual(code, 0)
                exported = json.loads((state_dir / "state.json").read_text())
                self.assertEqual(exported["version"], 1)
                self.assertNotIn("baseline", exported)
                foto = json.loads((state_dir / "last_foto.json").read_text())
                self.assertEqual([s["id"] for s in foto["sessions"]], ["worker-1"])
                self.assertEqual([pr["number"] for pr in foto["open_prs"]], [10])


if __name__ == "__main__":
    unittest.main()
