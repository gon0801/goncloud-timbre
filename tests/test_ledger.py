"""The typed ledger keeps the v1 file, reads a v2 file, and refuses an unknown one."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

from timbre import keys
from timbre.ledger import Ledger

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldProject, WorldSession  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATE_FIXTURES = ROOT / "tests" / "fixtures" / "state"
MACHINES = ("mac", "mini", "pc")
T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
DEAD_QUOTA_FIELDS = ("tz_label", "error_excerpt", "david_notified_at")


def _dump(payload: object) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _normalized_v1(payload: dict) -> dict:
    """The live file without the fields PR4 declares dead."""
    expected = copy.deepcopy(payload)
    expected.pop("hourly_sends", None)
    for wait in expected.get("quota_wait", {}).values():
        for dead in DEAD_QUOTA_FIELDS:
            wait.pop(dead, None)
    for check in expected.get("last_alert_check", {}).values():
        check.pop("orch_last_at", None)
    return expected


class TestTheLiveStatesKeepTheirShape(unittest.TestCase):
    def test_live_states_keep_their_v1_shape(self) -> None:
        for machine in MACHINES:
            path = STATE_FIXTURES / machine / "state.json"
            original = json.loads(path.read_text(encoding="utf-8"))
            expected = _normalized_v1(original)
            with self.subTest(machine=machine):
                ledger = Ledger.load(path)
                self.assertEqual(ledger.to_dict(), expected)
                with tempfile.TemporaryDirectory() as td:
                    out = Path(td) / "state.json"
                    ledger.save(out)
                    self.assertEqual(out.read_text(encoding="utf-8"), _dump(expected))


class TestTolerantLoading(unittest.TestCase):
    def test_a_mark_without_status_or_date_survives_and_is_not_pruned(self) -> None:
        payload = {
            "version": 1,
            "sent_keys": {
                "f9:proj-1:sess-1": {"nota": "un campo que Timbre no conoce"},
                "f1:proj-1:sess-2:2026-11-20T00:00:00Z": {"status": "sent"},
                "f1:proj-1:sess-3:2026-11-01T00:00:00Z": {
                    "status": "sent",
                    "sent_at": "2026-11-01T00:00:00Z",
                },
                "f1:proj-1:sess-4:2026-11-29T00:00:00Z": {
                    "status": "sent",
                    "created_at": "2026-11-29T00:00:00Z",
                },
            },
            # Prefixes production no longer writes: they load and expire by TTL.
            "covered_idle": {"sess-2": "2026-11-20T00:00:00Z"},
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text(_dump(payload), encoding="utf-8")
            ledger = Ledger.load(path)
            self.assertEqual(ledger.to_dict()["sent_keys"], payload["sent_keys"])
            self.assertEqual(ledger.covered_spell("sess-2"), "2026-11-20T00:00:00Z")
            undated = ledger.marks.get("f9:proj-1:sess-1")
            assert undated is not None
            self.assertIsNone(undated.status)
            self.assertIsNone(undated.updated_at)
            self.assertEqual(undated.extra, {"nota": "un campo que Timbre no conoce"})

            ledger.prune(T0)
            self.assertIn("f9:proj-1:sess-1", ledger.marks)
            self.assertIn("f1:proj-1:sess-2:2026-11-20T00:00:00Z", ledger.marks)
            self.assertIn("f1:proj-1:sess-4:2026-11-29T00:00:00Z", ledger.marks)
            self.assertNotIn("f1:proj-1:sess-3:2026-11-01T00:00:00Z", ledger.marks)
            self.assertIsNone(ledger.covered_spell("sess-2"))

            out = Path(td) / "saved.json"
            ledger.save(out)
            self.assertEqual(Ledger.load(out).to_dict(), ledger.to_dict())


def _world() -> AoWorld:
    world = AoWorld()
    world.projects["proj-1"] = WorldProject(id="proj-1", repo=None)
    world.sessions["orch-1"] = WorldSession(
        id="orch-1",
        project_id="proj-1",
        role="orchestrator",
        activity="idle",
        last_activity_at="2026-11-29T12:00:00Z",
        updated_at="2026-11-29T12:00:00Z",
    )
    world.sessions["worker-1"] = WorldSession(
        id="worker-1",
        project_id="proj-1",
        role="worker",
        activity="idle",
        last_activity_at="2026-11-29T11:50:00Z",
        updated_at="2026-11-29T11:50:00Z",
    )
    return world


def _run(state_dir: Path, world: AoWorld):
    import timbre

    return timbre.run_tick(
        state_dir=state_dir,
        machine="machine-test",
        runner=world,
        notifier=world.notifier,
        ao_bin="ao",
        gh_bin="gh",
        now=lambda: T0,
    )


class TestThePr4Loader(unittest.TestCase):
    def test_the_pr4_loader_reads_a_v2_state_without_resending(self) -> None:
        worker_idle = T0 - timedelta(minutes=10)
        f1_key = keys.f1("proj-1", "worker-1", worker_idle)
        f9_key = keys.f9("proj-1", "worker-1")
        v2 = {
            "version": 2,
            "sent_keys": {
                f1_key: {
                    "status": "sent",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "target": "orchestrator",
                    "kind": "F1_worker_idle",
                    "spoken_for": [f1_key],
                    "sticky": False,
                },
                f9_key: {
                    "status": "sent",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "target": "orchestrator",
                    "kind": "F9_worker_new",
                    "anchor": {"idle_at": "2026-11-29T11:50:00Z"},
                },
            },
            "pending_david_alerts": [],
            "last_alert_check": {},
            "unanswered_streak": {},
            "quota_wait": {},
            "ignored_failed_turns": {},
            "notified_nonstandard": {},
            "baseline": {"sessions": [["proj-1", "worker-1"]], "pr_ci": [], "cuts": {}},
            "f1_anchors": {"worker-1": {"project_id": "proj-1"}},
            "unreadable_since": {},
        }
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            path = state_dir / "state.json"
            path.write_text(_dump(v2), encoding="utf-8")
            world = _world()

            report = _run(state_dir, world)

            self.assertEqual(report.status, "ok")
            self.assertEqual(world.sends, [])
            self.assertIn("state_version_ahead", [a["event"] for a in report.actions])
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 1)
            self.assertNotIn("baseline", saved)
            self.assertNotIn("f1_anchors", saved)
            self.assertEqual(saved["sent_keys"][f1_key]["status"], "sent")
            self.assertNotIn("spoken_for", saved["sent_keys"][f1_key])
            self.assertNotIn("sticky", saved["sent_keys"][f1_key])
            self.assertNotIn("anchor", saved["sent_keys"][f9_key])

    def test_unknown_version_is_a_state_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            path = state_dir / "state.json"
            before = _dump({"version": 3, "sent_keys": {"f1:proj-1:worker-1:x": {"status": "sent"}}})
            path.write_text(before, encoding="utf-8")
            world = _world()

            report = _run(state_dir, world)

            self.assertEqual(report.status, "state_error")
            self.assertEqual(len(world.telegrams), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), before)
