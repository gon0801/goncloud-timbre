"""The v2 ledger keeps every v1 meaning, migrates in memory, and exports back."""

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

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldFault, WorldProject, WorldPr, WorldSession  # noqa: E402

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
    for key, cut in list((expected.get("pending_cuts") or {}).items()):
        cut_at = cut.get("cut_at") or cut.get("detected_at")
        project_id = cut.get("project_id")
        summary = cut.get("summary")
        if not isinstance(project_id, str) or not isinstance(summary, str) or not cut_at:
            expected["pending_cuts"].pop(key, None)
            continue
        normalized = {"project_id": project_id, "summary": summary, "cut_at": cut_at}
        if isinstance(cut.get("session_id"), str):
            normalized["session_id"] = cut["session_id"]
        expected["pending_cuts"][key] = normalized
    return expected


def _foto_payload(
    *,
    sessions: list[tuple[str, str]],
    prs: list[tuple[str, int, str]] = (),
    at: datetime = T0,
) -> dict:
    stamp = format_utc_timestamp(at)
    return {
        "schema_version": 1,
        "machine": "machine-test",
        "ao_version": "0.15.3",
        "captured_at": stamp,
        "projects": [],
        "sessions": [
            {
                "id": sid,
                "project_id": pid,
                "role": "worker",
                "status": "working",
                "activity": "idle",
                "is_terminated": False,
                "last_activity_at": stamp,
                "updated_at": stamp,
                "pr_numbers": [],
                "last_turn": None,
                "activity_detail": None,
                "progress": None,
                "open_turn": None,
                "failed_turns": [],
                "completed_turns": [],
                "progress_readable": True,
                "progress_covers_turn": True,
            }
            for pid, sid in sessions
        ],
        "reviews": [],
        "open_prs": [
            {
                "project_id": pid,
                "number": number,
                "state": "OPEN",
                "head_sha": "",
                "ci_state": ci,
                "updated_at": stamp,
            }
            for pid, number, ci in prs
        ],
        "gh_errors": [],
        "failed_gh_repos": [],
        "pending_reports": [],
        "reports_error": None,
        "gaps": [],
    }


# -- the three machines -------------------------------------------------------------


class TestTheThreeMachinesRoundTrip(unittest.TestCase):
    def test_v1_to_v2_round_trip_on_the_three_machines(self) -> None:
        for machine in MACHINES:
            with self.subTest(machine=machine):
                source = STATE_FIXTURES / machine / "state.json"
                last_foto_path = STATE_FIXTURES / machine / "last_foto.json"
                original = json.loads(source.read_text(encoding="utf-8"))
                foto_payload = json.loads(last_foto_path.read_text(encoding="utf-8"))

                ledger = Ledger.load(source)
                self.assertEqual(ledger.to_dict()["version"], 2)
                self.assertEqual(ledger.source_version, 1)
                self.assertTrue(ledger.needs_v1_backup)
                state1, foto1 = ledger.export_v1()
                self.assertEqual(state1, _normalized_v1(original))

                with tempfile.TemporaryDirectory() as td:
                    state_dir = Path(td)
                    atomic_write_json(state_dir / "state.json", state1)
                    if foto1 is not None:
                        atomic_write_json(state_dir / "last_foto.json", foto1)
                    again = Ledger.load(state_dir / "state.json")
                    state2, foto2 = again.export_v1()

                # v1 -> v2 -> v1 is stable: a second pass gives the same files.
                self.assertEqual(state1, state2)
                self.assertEqual(foto1, foto2)
                self.assertEqual(state1["version"], 1)
                self.assertNotIn("baseline", state1)
                self.assertNotIn("f1_anchors", state1)

                # Every mark of the v1 file survives with the fields v1 used.
                for key, raw in original["sent_keys"].items():
                    with self.subTest(machine=machine, key=key):
                        exported = state1["sent_keys"][key]
                        for field in (
                            "status",
                            "updated_at",
                            "target",
                            "kind",
                            "client_message_id",
                            "orch_id",
                            "covered",
                            "recover_failures",
                        ):
                            if field in raw:
                                self.assertEqual(exported.get(field), raw[field])
                        self.assertNotIn("spoken_for", exported)
                        self.assertNotIn("sticky", exported)
                        self.assertNotIn("anchor", exported)
                        if "f1_baseline" in raw:
                            self.assertEqual(exported["f1_baseline"], raw["f1_baseline"])

                # A pending notice's `covered_idle` became `spoken_for`, and the
                # export writes it back on the same mark.
                mark_raw = {
                    key: value
                    for key, value in original["sent_keys"].items()
                    if value.get("covered_idle")
                }
                for key, raw in mark_raw.items():
                    with self.subTest(machine=machine, pending=key):
                        self.assertEqual(
                            state1["sent_keys"][key]["covered_idle"],
                            raw["covered_idle"],
                        )

                # The baseline is what last_foto said, field by field.
                expected_sessions = {
                    (session["project_id"], session["id"])
                    for session in foto_payload["sessions"]
                }
                self.assertEqual(
                    {tuple(pair) for pair in again.baseline.to_dict()["sessions"]},
                    expected_sessions,
                )
                expected_prs = {
                    (pr["project_id"], pr["number"]): pr["ci_state"]
                    for pr in foto_payload["open_prs"]
                    if pr["state"].upper() == "OPEN"
                }
                self.assertEqual(
                    {
                        (pid, number): ci
                        for pid, number, ci in again.baseline.to_dict()["pr_ci"]
                    },
                    expected_prs,
                )

                # The v1 top-level `covered_idle` map is restored as it was.
                for session_id, spell in original.get("covered_idle", {}).items():
                    self.assertEqual(state1["covered_idle"].get(session_id), spell)

                # The sticky map is still written, and each entry is a sticky mark.
                for key in original.get("notified_nonstandard", {}):
                    self.assertEqual(state1["notified_nonstandard"][key], original["notified_nonstandard"][key])
                    self.assertTrue(again.marks.sticky(key))

    def test_the_exported_files_are_the_v1_shape_the_old_code_reads(self) -> None:
        ledger = Ledger.load(STATE_FIXTURES / "mac" / "state.json")
        state, foto = ledger.export_v1()
        self.assertEqual(set(state), {
            "version",
            "sent_keys",
            "last_alert_check",
            "unanswered_streak",
            "pending_david_alerts",
            "quota_wait",
            "ignored_failed_turns",
            "notified_nonstandard",
            "pending_cuts",
            "covered_idle",
        })
        assert foto is not None
        from timbre.models import Foto

        loaded = Foto.from_dict(foto)
        self.assertGreater(len(loaded.sessions), 0)
        self.assertTrue(all(pr.state == "OPEN" for pr in loaded.open_prs))


class TestGeneratedV1Shapes(unittest.TestCase):
    CASES = (
        {},
        {"sent_keys": {}},
        {
            "sent_keys": {
                "f9:proj-1:sess-1": {"status": "sent", "nota": "campo desconocido"},
                "f1:proj-1:sess-2:2026-11-20T00:00:00Z": {"status": "sent"},
            }
        },
        {
            "sent_keys": {
                "f9:proj-1:sess-1": {
                    "status": "pending_send",
                    "updated_at": "2026-11-29T10:00:00Z",
                    "client_message_id": "a" * 24,
                    "covered_idle": {"sess-1": "2026-11-29T09:59:00Z"},
                    "f1_baseline": {
                        "idle_at": "2026-11-29T09:58:00Z",
                        "orch_last_at": "2026-11-29T09:59:30Z",
                    },
                },
                "f7:proj-1:sess-1:turn-1": {
                    "status": "pending_send",
                    "updated_at": "2026-11-29T10:00:00Z",
                    "covered_idle": {"sess-1": "2026-11-29T09:57:00Z"},
                },
            },
            "pending_cuts": {
                "f7:proj-1:sess-1:turn-1": {
                    "project_id": "proj-1",
                    "session_id": "sess-1",
                    "summary": "corte",
                    "detected_at": "2026-11-29T09:55:00Z",
                }
            },
            "covered_idle": {"sess-1": "2026-11-29T09:50:00Z"},
            "notified_nonstandard": {"nonstd:machine:sess-9:waiting_input": "2026-11-29T09:40:00Z"},
        },
        {
            "sent_keys": {
                "f2b:proj-1:pr1:sha-1:passing": {
                    "status": "sent",
                    "updated_at": "2026-11-29T10:00:00Z",
                    "target": "orchestrator",
                    "kind": "F2_ci_done",
                    "client_message_id": "b" * 24,
                    "covered": ["f2b:proj-1:pr1:sha-1:passing"],
                }
            },
            "quota_wait": {
                "proj-1": {
                    "since": "2026-11-29T09:00:00Z",
                    "source_session_id": "sess-1",
                    "source_turn_id": "turn-1",
                    "resume_at": None,
                    "next_check": "2026-11-29T10:15:00Z",
                }
            },
        },
    )

    def _last_foto(self) -> dict:
        return _foto_payload(sessions=[("proj-1", "sess-1")], prs=[("proj-1", 1, "pending")])

    def test_generated_v1_shapes_round_trip_and_never_lose_a_mark(self) -> None:
        for index, case in enumerate(self.CASES):
            with self.subTest(case=index):
                payload = {"version": 1, "sent_keys": {}, **copy.deepcopy(case)}
                with tempfile.TemporaryDirectory() as td:
                    state_dir = Path(td)
                    atomic_write_json(state_dir / "state.json", payload)
                    atomic_write_json(state_dir / "last_foto.json", self._last_foto())
                    ledger = Ledger.load(state_dir / "state.json")
                    state1, foto1 = ledger.export_v1()
                    for key in payload["sent_keys"]:
                        with self.subTest(case=index, key=key):
                            self.assertEqual(
                                state1["sent_keys"][key].get("status"),
                                payload["sent_keys"][key].get("status"),
                            )
                            self.assertEqual(
                                state1["sent_keys"][key].get("updated_at"),
                                payload["sent_keys"][key].get("updated_at"),
                            )
                    atomic_write_json(state_dir / "state.json", state1)
                    if foto1 is not None:
                        atomic_write_json(state_dir / "last_foto.json", foto1)
                    state2, foto2 = Ledger.load(state_dir / "state.json").export_v1()
                    self.assertEqual(state1, state2)
                    self.assertEqual(foto1, foto2)

    def test_a_pending_mark_keeps_its_covered_idle_without_last_foto(self) -> None:
        spell = "2026-11-29T09:50:00Z"
        f1_key = keys.f1("proj-1", "sess-1", spell)
        f9_key = "f9:proj-1:sess-1"
        f7_key = "f7:proj-1:sess-1:turn-1"
        payload = {
            "version": 1,
            "sent_keys": {
                f9_key: {
                    "status": "pending_send",
                    "updated_at": "2026-11-29T09:55:00Z",
                    "client_message_id": "a" * 24,
                    "covered_idle": {"sess-1": spell},
                },
                f7_key: {
                    "status": "pending_send",
                    "updated_at": "2026-11-29T09:55:00Z",
                    "client_message_id": "b" * 24,
                    "covered_idle": {"sess-1": spell},
                },
            },
        }
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", payload)
            ledger = Ledger.load(state_dir / "state.json")
            for fact_key in (f9_key, f7_key):
                mark = ledger.marks.get(fact_key)
                assert mark is not None
                self.assertEqual(mark.spoken_for, (f1_key,))
            # Once confirmed, the F1 the cut/F9 spoke for is suppressed and the v1
            # export keeps the spell on the mark.
            ledger.marks.confirm((f7_key,), cid="b" * 24, orch_id="orch-1", at=T0)
            self.assertTrue(ledger.marks.delivered(f1_key))
            state, _ = ledger.export_v1()
            self.assertEqual(state["sent_keys"][f7_key]["covered_idle"], {"sess-1": spell})

    def test_covered_idle_survives_a_missing_last_foto_when_a_mark_names_the_project(self) -> None:
        spell = "2026-11-29T09:50:00Z"
        payload = {
            "version": 1,
            "sent_keys": {
                "f9:proj-1:sess-1": {
                    "status": "sent",
                    "updated_at": "2026-11-29T09:55:00Z",
                }
            },
            "covered_idle": {"sess-1": spell},
        }
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", payload)
            ledger = Ledger.load(state_dir / "state.json")
            self.assertEqual(ledger.covered_spell("sess-1"), spell)
            self.assertTrue(ledger.marks.delivered(keys.f1("proj-1", "sess-1", spell)))

    def test_a_delivered_pending_cut_is_not_migrated_as_an_edge(self) -> None:
        cut_key = "f7:proj-1:sess-1:turn-1"
        payload = {
            "version": 1,
            "sent_keys": {cut_key: {"status": "sent", "updated_at": "2026-11-29T10:00:00Z"}},
            "pending_cuts": {
                cut_key: {
                    "project_id": "proj-1",
                    "session_id": "sess-1",
                    "summary": "corte",
                    "cut_at": "2026-11-29T09:59:00Z",
                }
            },
        }
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", payload)
            atomic_write_json(state_dir / "last_foto.json", self._last_foto())
            ledger = Ledger.load(state_dir / "state.json")
            self.assertEqual(ledger.baseline.cut_items(), ())

    def test_a_known_session_whose_item_was_unreadable_keeps_its_place(self) -> None:
        foto = self._last_foto()
        foto["sessions"].append(
            {
                **foto["sessions"][0],
                "id": "sess-2",
            }
        )
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            atomic_write_json(state_dir / "state.json", {"version": 1})
            atomic_write_json(state_dir / "last_foto.json", foto)
            ledger = Ledger.load(state_dir / "state.json")
            self.assertEqual(
                ledger.baseline.sessions,
                frozenset({("proj-1", "sess-1"), ("proj-1", "sess-2")}),
            )


class TestGeneratedV1WithAFixedSeed(unittest.TestCase):
    """The same full round trip over generated v1 shapes with a fixed seed."""

    def _case(self, seed: int) -> tuple[dict, dict]:
        rnd = random.Random(seed)
        spell1 = "2026-11-20T10:00:00Z"
        spell2 = "2026-11-20T11:00:00Z"
        spell3 = "2026-11-20T12:00:00Z"
        sent: dict[str, object] = {
            "f9:proj-1:sess-1": {
                "status": "sent",
                "updated_at": "2026-11-20T10:05:00Z",
                "target": "orchestrator",
                "kind": "F9_worker_new",
                "client_message_id": "a" * 24,
                "orch_id": "orch-1",
            },
            "f1:proj-1:sess-1:" + spell1: {
                "status": "sent",
                "updated_at": "2026-11-20T10:06:00Z",
                "target": "orchestrator",
                "kind": "F1_worker_idle",
                "client_message_id": "b" * 24,
                "orch_id": "orch-1",
            },
            "f1:proj-1:sess-2:" + spell2: {
                "status": "pending_send",
                "updated_at": "2026-11-20T11:05:00Z",
                "client_message_id": "c" * 24,
                "orch_id": "orch-1",
                "covered_idle": {"sess-2": spell2},
            },
            "f7:proj-1:sess-1:turn-1": {
                "status": "sent",
                "updated_at": "2026-11-20T10:07:00Z",
                "target": "orchestrator",
                "kind": "F7_turn_cut",
                "client_message_id": "d" * 24,
                "orch_id": "orch-1",
                "covered": ["f7:proj-1:sess-1:turn-1"],
            },
            "f9:proj-1:sess-3": {
                "status": "sent",
                "updated_at": "2026-11-20T12:05:00Z",
                "target": "orchestrator",
                "kind": "F9_worker_new",
                "client_message_id": "e" * 24,
                "orch_id": "orch-1",
            },
        }
        if rnd.random() < 0.5:
            sent["f9:proj-1:sess-1"]["f1_baseline"] = {
                "idle_at": spell1,
                "orch_last_at": "2026-11-20T10:04:00Z",
                "wake_turn_id": "turn-1",
            }
        if rnd.random() < 0.5:
            sent["f9:proj-1:sess-1"]["nota"] = "campo desconocido"
        if rnd.random() < 0.5:
            sent["f7:proj-1:sess-1:turn-1"]["recover_failures"] = 1
        cut = {
            "project_id": "proj-1",
            "session_id": "sess-1",
            "summary": "corte",
        }
        if rnd.random() < 0.5:
            cut["cut_at"] = "2026-11-20T10:08:00Z"
        else:
            cut["detected_at"] = "2026-11-20T10:09:00Z"
        payload = {
            "version": 1,
            "sent_keys": sent,
            "hourly_sends": {"proj-1": ["2026-11-20T10:00:00Z"]},
            "pending_david_alerts": [
                {
                    "fact_key": "f4:proj-1:orch-1:2026-11-20T10:00:00Z",
                    "text": "alerta en cola",
                    "queued_at": "2026-11-20T10:01:00Z",
                    "kind": "F4_orch_terminated",
                    "project_id": "proj-1",
                }
            ],
            "last_alert_check": {
                "proj-1": {
                    "fact_key": "f1:proj-1:sess-1:" + spell1,
                    "sent_at": "2026-11-20T10:06:00Z",
                    "orch_id": "orch-1",
                    "orch_last_at": "2026-11-20T10:04:00Z",
                }
            },
            "unanswered_streak": {"proj-1": 1},
            "quota_wait": {
                "proj-1": {
                    "since": "2026-11-20T09:00:00Z",
                    "source_session_id": "sess-1",
                    "source_turn_id": "turn-1",
                    "resume_at": None,
                    "next_check": "2026-11-20T10:00:00Z",
                    "seen_turn_ids": ["turn-1"],
                    "probe_seq": 0,
                    "resume_source": None,
                    "notice_pending": False,
                    "kind": "unknown",
                    "provider": None,
                    "default_provider": None,
                }
            },
            "ignored_failed_turns": {"proj-1": ["turn-1"]},
            "notified_nonstandard": {
                "nonstd:machine-test:sess-9:waiting_input": "2026-11-20T09:30:00Z"
            },
            "pending_cuts": {"f7:proj-1:sess-1:turn-2": cut},
            "covered_idle": {"sess-3": spell3},
            "unreadable_since": {"proj-1": "2026-11-20T09:10:00Z"},
        }
        foto = _foto_payload(
            sessions=[("proj-1", "sess-1"), ("proj-1", "sess-2"), ("proj-1", "sess-3")],
            prs=[("proj-1", 10, "pending")],
        )
        return payload, foto

    def test_generated_fixed_seeds_round_trip_exactly(self) -> None:
        for seed in range(12):
            with self.subTest(seed=seed):
                payload, foto = self._case(seed)
                with tempfile.TemporaryDirectory() as td:
                    state_dir = Path(td)
                    atomic_write_json(state_dir / "state.json", payload)
                    atomic_write_json(state_dir / "last_foto.json", foto)
                    ledger = Ledger.load(state_dir / "state.json")
                    state1, foto1 = ledger.export_v1()
                    self.assertEqual(state1, _normalized_v1(payload))
                    atomic_write_json(state_dir / "state.json", state1)
                    if foto1 is not None:
                        atomic_write_json(state_dir / "last_foto.json", foto1)
                    state2, foto2 = Ledger.load(state_dir / "state.json").export_v1()
                    self.assertEqual(state1, state2)
                    self.assertEqual(foto1, foto2)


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
            "covered_idle": {"sess-2": "2026-11-20T00:00:00Z"},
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


# -- the v2 file ---------------------------------------------------------------------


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
            "notified_nonstandard": {},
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


# -- a real tick's migration order ---------------------------------------------------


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


def _run(state_dir: Path, world: AoWorld, at: datetime = T0):
    import timbre

    return timbre.run_tick(
        state_dir=state_dir,
        machine="machine-test",
        runner=world,
        notifier=world.notifier,
        ao_bin="ao",
        gh_bin="gh",
        now=lambda: at,
    )


def _pending_edge_setup() -> tuple[dict, dict]:
    """A v1 file with a known worker and one pending CI, and last_foto that agrees."""
    f9_key = keys.f9("proj-1", "worker-1")
    state = {
        "version": 1,
        "sent_keys": {
            f9_key: {
                "status": "sent",
                "updated_at": "2026-11-29T11:55:00Z",
                "target": "orchestrator",
                "kind": "F9_worker_new",
            }
        },
    }
    foto = _foto_payload(
        sessions=[("proj-1", "worker-1")],
        prs=[("proj-1", 10, "pending")],
    )
    return state, foto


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


# -- the loader an emergency rollback lands on --------------------------------------


class _Pr4State:
    """What PR4's loader reads out of a `state.json`, field by field.

    A live mirror of the merge `a5235b0`: `version` 1 and 2 are known, a v2 mark keeps
    `status` and `covered_idle` and drops `spoken_for`, `sticky` and `anchor`, and the
    only coverage the old code can see is `covered_idle`, at the top level
    (`Ledger.covered_spell`) and on a pending mark (`Marks.covered_spell`).
    `action` is the filter chain of its `run_tick`: coverage first, then a delivered
    mark, then a pending one that becomes a `--recover-only`.
    """

    def __init__(self, payload: dict) -> None:
        self.version = payload.get("version", 1)
        self.marks: dict[str, dict] = {}
        for key, raw in (payload.get("sent_keys") or {}).items():
            if not isinstance(raw, dict):
                continue
            covered = raw.get("covered_idle")
            self.marks[key] = {
                "status": raw.get("status"),
                "covered_idle": dict(covered) if isinstance(covered, dict) else {},
            }
        root = payload.get("covered_idle")
        self.covered = dict(root) if isinstance(root, dict) else {}

    def covered_spell(self, session_id: str) -> str | None:
        return self.covered.get(session_id)

    def action(self, project_id: str, session_id: str, spell: str) -> str:
        """`send`, `recover` or `skip` for one F1 fact, as PR4 decides it."""
        fact_key = keys.f1(project_id, session_id, spell)
        if self.covered_spell(session_id) == spell:
            return "skip"  # `_is_covered_idle`: a delivered notice already said it
        mark = self.marks.get(fact_key)
        if mark is not None and mark["status"] == "sent":
            return "skip"
        if mark is not None and mark["status"] == "pending_send":
            return "recover"
        return "send"

    def recover(self, fact_key: str) -> dict[str, str]:
        """A recovery that succeeds: `confirm` drops the lists, `cover_spells` keeps
        the spells the recovered notice spoke for in the top-level map."""
        recorded = dict((self.marks.get(fact_key) or {}).get("covered_idle") or {})
        self.marks[fact_key] = {"status": "sent", "covered_idle": {}}
        self.covered.update(recorded)
        return recorded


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
