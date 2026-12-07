"""The v2 ledger: tolerant loading, pruning and the v2 file it writes."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
import sys
import tempfile
import unittest

from timbre import keys
from timbre.ledger import Baseline, CutMemo, F1Anchor, Ledger, Mark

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
            self.assertFalse(
                any(
                    "sess-3" in fact
                    for key, mark in ledger.marks.items()
                    for fact in (key, *mark.spoken_for)
                )
            )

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


class TestTheWholeStateRoundTrip(unittest.TestCase):
    def _ledger(self) -> Ledger:
        return Ledger(
            baseline=Baseline(
                sessions=frozenset({("proj-1", "worker-1")}),
                pr_ci={("proj-1", 10): "pending", ("proj-1", 20): "passing"},
                cuts={
                    "f7:proj-1:worker-1": CutMemo(
                        project_id="proj-1",
                        session_id="worker-1",
                        summary="AO cortó el turno",
                        cut_at=T0,
                    )
                },
            ),
            f1_anchors={
                "worker-1": F1Anchor(
                    project_id="proj-1",
                    idle_at="2026-11-29T11:50:00Z",
                    orch_last_at="2026-11-29T11:50:00Z",
                    orch_id="orch-1",
                    sent_at=T0,
                )
            },
            unreadable_since={"proj-2": "2026-11-29T11:58:00Z"},
        )

    def test_baseline_anchors_and_unreadable_come_back_identical(self) -> None:
        ledger = self._ledger()

        payload = ledger.to_dict()

        self.assertEqual(
            payload["baseline"]["pr_ci"],
            [["proj-1", 10, "pending"], ["proj-1", 20, "passing"]],
        )
        self.assertIn("f7:proj-1:worker-1", payload["baseline"]["cuts"])
        self.assertEqual(payload["unreadable_since"], {"proj-2": "2026-11-29T11:58:00Z"})
        back = Ledger.from_dict(payload)
        self.assertEqual(back.to_dict(), payload)
        self.assertEqual(back.baseline.pr_ci, ledger.baseline.pr_ci)
        self.assertEqual(back.baseline.cuts, ledger.baseline.cuts)
        self.assertEqual(back.f1_anchors, ledger.f1_anchors)
        self.assertEqual(back.unreadable_since, ledger.unreadable_since)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ledger.save(path)
            self.assertEqual(Ledger.load(path).to_dict(), payload)

    def test_each_malformed_field_degrades_alone_and_unknown_keys_are_ignored(self) -> None:
        payload = {
            "version": 2,
            "sent_keys": {"f9:proj-1:worker-1": {"status": "sent"}},
            "baseline": {
                "sessions": "no es una lista",
                "pr_ci": [["proj-1", 10, "pending"], ["proj-1", True, "passing"]],
                "cuts": {"f7:proj-1:worker-1": {"project_id": "proj-1"}},
                "un_campo_que_timbre_no_conoce": 1,
            },
            "f1_anchors": {"worker-1": {"project_id": "proj-1"}},
            "unreadable_since": {"proj-2": 5, "proj-3": "2026-11-29T11:58:00Z"},
            "campo_desconocido": True,
        }

        ledger = Ledger.from_dict(payload)

        self.assertEqual(ledger.baseline.sessions, frozenset())
        self.assertEqual(ledger.baseline.pr_ci, {("proj-1", 10): "pending"})
        self.assertEqual(ledger.baseline.cuts, {})
        self.assertEqual(ledger.f1_anchors, {})
        self.assertEqual(ledger.unreadable_since, {"proj-3": "2026-11-29T11:58:00Z"})
        self.assertIn("f9:proj-1:worker-1", ledger.marks)

    def test_a_v1_state_keeps_its_marks_and_starts_baseline_and_anchors_empty(self) -> None:
        payload = {
            "version": 1,
            "sent_keys": {"f9:proj-1:worker-1": {"status": "sent"}},
            "baseline": {
                "sessions": [["proj-1", "worker-1"]],
                "pr_ci": [["proj-1", 10, "pending"]],
                "cuts": {},
            },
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

        ledger = Ledger.from_dict(payload)

        self.assertEqual(ledger.baseline, Baseline())
        self.assertEqual(ledger.f1_anchors, {})
        self.assertIn("f9:proj-1:worker-1", ledger.marks)


class TestTheMarkRoundTrip(unittest.TestCase):
    def _mark(self) -> Mark:
        return Mark(
            status="sent",
            updated_at=T0,
            target="david",
            kind="quota_wait",
            client_message_id="cid-1",
            orch_id="orch-1",
            covered=("k1", "k2"),
            spoken_for=("f1:proj-1:w-1:2026-11-29T11:50:00Z",),
            recover_failures=2,
            sticky=True,
            anchor=F1Anchor(
                project_id="proj-1",
                idle_at="2026-11-29T11:50:00Z",
                orch_last_at="2026-11-29T11:50:00Z",
                orch_id="orch-1",
                sent_at=T0,
                wake_turn_id="turn-1",
            ),
            extra={"nota": "campo que v2 no conoce"},
        )

    def test_a_full_mark_returns_identical_and_keeps_unknown_fields(self) -> None:
        mark = self._mark()

        payload = mark.to_dict()

        self.assertEqual(
            list(payload),
            [
                "status",
                "updated_at",
                "target",
                "kind",
                "client_message_id",
                "orch_id",
                "covered",
                "spoken_for",
                "recover_failures",
                "sticky",
                "anchor",
                "nota",
            ],
        )
        self.assertEqual(payload["nota"], "campo que v2 no conoce")
        self.assertEqual(Mark.from_dict(payload), mark)
        self.assertEqual(Mark.from_dict(payload).to_dict(), payload)

    def test_an_empty_mark_writes_no_option(self) -> None:
        self.assertEqual(Mark().to_dict(), {})

    def test_a_field_of_the_wrong_type_degrades_alone(self) -> None:
        payload = {
            "status": 5,
            "updated_at": "no-es-fecha",
            "target": 3,
            "kind": [],
            "client_message_id": {},
            "orch_id": 9,
            "covered": "no-es-lista",
            "spoken_for": [1, "f1:proj-1:w-1:2026-11-29T11:50:00Z"],
            "recover_failures": True,
            "sticky": "yes",
            "anchor": "no-es-objeto",
            "nota": "se conserva",
        }

        mark = Mark.from_dict(payload)

        self.assertIsNone(mark.status)
        self.assertIsNone(mark.updated_at)
        self.assertIsNone(mark.target)
        self.assertIsNone(mark.kind)
        self.assertIsNone(mark.client_message_id)
        self.assertIsNone(mark.orch_id)
        self.assertEqual(mark.covered, ())
        self.assertEqual(mark.spoken_for, ("f1:proj-1:w-1:2026-11-29T11:50:00Z",))
        self.assertEqual(mark.recover_failures, 0)
        self.assertFalse(mark.sticky)
        self.assertIsNone(mark.anchor)
        self.assertEqual(mark.extra, {"nota": "se conserva"})


if __name__ == "__main__":
    unittest.main()
