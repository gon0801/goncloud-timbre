"""A `version: 1` file on disk: a cold start with one warning, never a `state_error`.

PR11 removes the v1 migration. Deleting a v1 file would resend everything still in
force, so `Ledger.load` keeps the pieces whose name did not change, starts the
baseline empty and asks for one `remigrated_v1` warning per file fingerprint. The
sticky mark is the only memory a nonstandard alert has, so it never expires.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
import io
import sys
import tempfile
import unittest
from unittest import mock

from timbre import keys
from timbre.cli import main
from timbre.ledger import Ledger
from timbre.models import format_utc_timestamp
from timbre.store import SilenceStore, atomic_write_json

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldFault, WorldProject, WorldSession  # noqa: E402
from support.ledger_fixtures import T0, _run, _world  # noqa: E402


def _events(report, name: str) -> list[dict]:
    return [action for action in report.actions if action.get("event") == name]


class TestTheV1StateOnDisk(unittest.TestCase):
    def test_a_v1_state_is_a_cold_start_with_one_remigrated_warning(self) -> None:
        idle_at = T0 - timedelta(minutes=10)
        f1_key = keys.f1("proj-1", "worker-1", idle_at)
        state = {
            "version": 1,
            "sent_keys": {
                f1_key: {
                    "status": "sent",
                    "updated_at": format_utc_timestamp(T0 - timedelta(minutes=9)),
                    "target": "orchestrator",
                    "kind": "F1_worker_idle",
                },
            },
        }
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            # No `last_foto.json` and no `respaldos/`: the warning cannot depend on them.
            loaded = Ledger.load(state_dir / "state.json")
            self.assertTrue(loaded.remigrated_v1)
            self.assertIsNotNone(loaded.remigrated_fingerprint)
            self.assertIsNone(loaded.baseline.sessions)
            self.assertTrue(loaded.marks.delivered(f1_key))

            world = _world()
            report = _run(state_dir, world, T0)

            self.assertEqual(report.status, "ok")
            self.assertNotIn("state_error", [action.get("event") for action in report.actions])
            # The delivered F1 is kept: it is not recovered nor sent again.
            self.assertEqual(world.sends, [])
            remigrated = _events(report, "remigrated_v1")
            self.assertEqual(len(remigrated), 1)
            self.assertEqual(len(world.telegrams), 1)
            self.assertIn("versión 1", world.telegrams[0])

            saved = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 2)
            self.assertNotIn("notified_nonstandard", saved)
            self.assertEqual(saved["sent_keys"][f1_key]["status"], "sent")

            # A second tick loads v2: the warning is not repeated.
            second = _run(state_dir, world, T0 + timedelta(minutes=1))
            self.assertEqual(second.status, "ok")
            self.assertEqual(_events(second, "remigrated_v1"), [])
            self.assertEqual(len(world.telegrams), 1)
            self.assertEqual(world.sends, [])

    def test_a_failed_remigration_telegram_is_queued_and_retried(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", {"version": 1})
            world = _world()
            world.telegram_failing = True

            first = _run(state_dir, world, T0)

            self.assertEqual(first.status, "ok")
            self.assertEqual(json.loads((state_dir / "state.json").read_text())["version"], 2)
            self.assertEqual(len(world.telegrams), 1)
            remigrated = _events(first, "remigrated_v1")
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

    def test_a_v1_state_still_sounds_when_the_same_tick_breaks_its_contract(self) -> None:
        # The tick's first write would turn the v1 file into v2 and take the evidence
        # with it, so the warning is decided and sent before AO is read.
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", {"version": 1})
            world = _world()
            world.faults.append(
                WorldFault(prefix=["project", "ls"], returncode=0, stdout='{"projects": 3}')
            )

            report = _run(state_dir, world, T0)

            self.assertEqual(report.status, "cli_contract_error")
            self.assertEqual(len(world.telegrams), 2)
            self.assertIn("versión 1", world.telegrams[0])
            self.assertIn("Contrato roto", world.telegrams[1])
            self.assertEqual(len(_events(report, "remigrated_v1")), 1)

    def test_silence_rm_on_a_v1_state_queues_the_warning_and_the_next_tick_delivers_it(self) -> None:
        idle_at = T0 - timedelta(minutes=10)
        f1_key = keys.f1("proj-1", "worker-1", idle_at)
        state = {
            "version": 1,
            "sent_keys": {
                f1_key: {
                    "status": "sent",
                    "updated_at": format_utc_timestamp(T0 - timedelta(minutes=9)),
                    "target": "orchestrator",
                    "kind": "F1_worker_idle",
                },
            },
        }
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)
            silence = SilenceStore()
            silence.add("proj-1", "manual", T0 - timedelta(minutes=1))
            silence.save(state_dir / "silence.json")

            out = io.StringIO()
            code = main(
                ["silence", "rm", "proj-1", "--state-dir", str(state_dir), "--json"],
                stdout=out,
            )

            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["action"], "removed")
            saved = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 2)
            queued = saved["pending_david_alerts"]
            self.assertEqual(len(queued), 1)
            alert_key = queued[0]["fact_key"]
            self.assertEqual(queued[0]["kind"], "remigrated_v1")
            events = [
                json.loads(line)
                for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            remigrated = [event for event in events if event.get("event") == "remigrated_v1"]
            self.assertEqual(len(remigrated), 1)
            self.assertTrue(remigrated[0]["queued"])
            self.assertFalse(remigrated[0]["notified"])
            self.assertEqual(remigrated[0]["fact_key"], alert_key)

            world = _world()
            report = _run(state_dir, world, T0)

            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.telegrams), 1)
            self.assertIn("versión 1", world.telegrams[0])
            self.assertEqual(world.sends, [])
            self.assertEqual(
                json.loads((state_dir / "state.json").read_text(encoding="utf-8"))[
                    "pending_david_alerts"
                ],
                [],
            )
            self.assertTrue(Ledger.load(state_dir / "state.json").marks.delivered(alert_key))

            second = _run(state_dir, world, T0 + timedelta(minutes=1))
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.telegrams), 1)
            self.assertEqual(world.sends, [])

    def test_a_failed_ledger_write_on_a_v1_state_leaves_no_phantom_event(self) -> None:
        # The state is written before the silence and before the telemetry event: a
        # failed ledger write must leave the silence in force and no `remigrated_v1`
        # line describing a write that never happened.
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", {"version": 1})
            silence = SilenceStore()
            silence.add("proj-1", "manual", T0 - timedelta(minutes=1))
            silence.save(state_dir / "silence.json")

            with mock.patch.object(Ledger, "save", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    main(["silence", "rm", "proj-1", "--state-dir", str(state_dir)])

            self.assertTrue(SilenceStore.load(state_dir / "silence.json").is_silenced("proj-1"))
            events_path = state_dir / "events.jsonl"
            events = (
                []
                if not events_path.exists()
                else [
                    json.loads(line)
                    for line in events_path.read_text(encoding="utf-8").splitlines()
                ]
            )
            self.assertEqual(
                [event for event in events if event.get("event") == "remigrated_v1"], []
            )
            # The v1 file is untouched: the retry can still warn once.
            self.assertEqual(
                json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["version"], 1
            )

    def test_a_sticky_mark_survives_a_clock_jump_and_never_rewrites_the_v1_map(self) -> None:
        old = T0 - timedelta(days=8)
        key = "nonstd:machine-test:orch-1:waiting_input"
        state = {
            "version": 2,
            "sent_keys": {
                key: {
                    "status": "sent",
                    "updated_at": format_utc_timestamp(old),
                    "target": "david",
                    "kind": "waiting_input_activity",
                    "sticky": True,
                },
            },
            "baseline": {"sessions": [["proj-1", "orch-1"]], "pr_ci": [], "cuts": {}},
        }
        world = AoWorld()
        world.projects["proj-1"] = WorldProject(id="proj-1", repo=None)
        world.sessions["orch-1"] = WorldSession(
            id="orch-1",
            project_id="proj-1",
            role="orchestrator",
            activity="waiting_input",
            last_activity_at=format_utc_timestamp(T0),
            updated_at=format_utc_timestamp(T0),
        )
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", state)

            report = _run(state_dir, world, T0)

            self.assertEqual(report.status, "ok")
            # Eight days later the nonstandard fact would sound again if the prune
            # had dropped its mark; the sticky mark keeps David quiet.
            self.assertEqual(world.telegrams, [])
            self.assertEqual(_events(report, "nonstandard_session_activity"), [])
            saved = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertNotIn("notified_nonstandard", saved)
            self.assertTrue(saved["sent_keys"][key]["sticky"])
            self.assertTrue(Ledger.load(state_dir / "state.json").marks.sticky(key))


if __name__ == "__main__":
    unittest.main()
