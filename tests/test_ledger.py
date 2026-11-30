"""The v2 ledger: tolerant loading, pruning and the v2 file it writes."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
import sys
import tempfile
import unittest

from timbre import keys
from timbre.ledger import Ledger

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ledger_fixtures import T0, _dump, _run, _world  # noqa: E402


class TestTolerantLoading(unittest.TestCase):
    def test_a_mark_without_status_or_date_survives_and_is_not_pruned(self) -> None:
        payload = {
            "version": 2,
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
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text(_dump(payload), encoding="utf-8")
            ledger = Ledger.load(path)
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
            # The undated mark for later the same day survives; the old spell does not
            # leave a delivered F1 behind once it is pruned.
            ledger.prune(T0 + timedelta(days=30))
            self.assertIsNone(ledger.covered_spell("sess-3"))

            out = Path(td) / "saved.json"
            ledger.save(out)
            self.assertEqual(Ledger.load(out).to_dict(), ledger.to_dict())


class TestTheV2Loader(unittest.TestCase):
    def test_a_v2_state_loads_without_resending_and_stays_v2(self) -> None:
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
                },
                f9_key: {
                    "status": "sent",
                    "updated_at": "2026-11-29T11:55:00Z",
                    "target": "orchestrator",
                    "kind": "F9_worker_new",
                    "anchor": {
                        "project_id": "proj-1",
                        "idle_at": "2026-11-29T11:50:00Z",
                        "orch_last_at": "2026-11-29T11:50:00Z",
                        "orch_id": "orch-1",
                        "sent_at": "2026-11-29T11:55:00Z",
                    },
                },
            },
            "pending_david_alerts": [],
            "last_alert_check": {},
            "unanswered_streak": {},
            "quota_wait": {},
            "ignored_failed_turns": {},
            "baseline": {"sessions": [["proj-1", "worker-1"]], "pr_ci": [], "cuts": {}},
            "f1_anchors": {
                "worker-1": {
                    "project_id": "proj-1",
                    "idle_at": "2026-11-29T11:50:00Z",
                    "orch_last_at": "2026-11-29T11:50:00Z",
                    "orch_id": "orch-1",
                    "sent_at": "2026-11-29T11:55:00Z",
                }
            },
        }
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            path = state_dir / "state.json"
            path.write_text(_dump(v2), encoding="utf-8")
            world = _world()

            report = _run(state_dir, world)

            self.assertEqual(report.status, "ok")
            self.assertEqual(world.sends, [])
            self.assertNotIn("state_version_ahead", [a["event"] for a in report.actions])
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 2)
            self.assertEqual(saved["sent_keys"][f1_key]["status"], "sent")
            self.assertEqual(saved["sent_keys"][f1_key]["spoken_for"], [f1_key])
            self.assertIn("baseline", saved)
            self.assertIn("f1_anchors", saved)
            self.assertNotIn("notified_nonstandard", saved)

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


if __name__ == "__main__":
    unittest.main()
