"""The tools of the replay net: duplicate finder, state redactor, replay_diff guards."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

from timbre.dispatch import fact_client_message_id

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from replay.harness import Workspace, run_segment  # noqa: E402
from replay.scenarios import generate  # noqa: E402


def _load_tool(name: str):
    spec = importlib.util.spec_from_file_location(f"tool_{name}", ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


dup_sends = _load_tool("dup_sends")
redact_state = _load_tool("redact_state")
replay_diff = _load_tool("replay_diff")


def _event(ts: str, name: str, key: str | None = None) -> str:
    event = {"ts": ts, "event": name}
    if key is not None:
        event["fact_key"] = key
    return json.dumps(event)


class TestDupSends(unittest.TestCase):
    def _run(self, lines: list[str], since: str) -> tuple[int, dict]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = dup_sends.main([str(path), "--since", since])
        return code, json.loads(out.getvalue())

    def test_a_key_sent_twice_after_since_is_a_duplicate(self) -> None:
        code, summary = self._run(
            [
                _event("2026-11-29T17:00:00Z", "sent", "f9:proj-1:sess-2"),
                _event("2026-11-29T18:01:00Z", "sent", "f9:proj-1:sess-2"),
                _event("2026-11-29T18:02:00Z", "recovered", "f9:proj-1:sess-2"),
                _event("2026-11-29T18:03:00Z", "notified_david", "f4:proj-1:sess-1:2026-11-29T18:00:00Z"),
                _event("2026-11-29T18:04:00Z", "notified_david"),
                _event("2026-11-29T18:05:00Z", "deferred_active", "f1:proj-1:sess-2:x"),
                "not json",
            ],
            "2026-11-29T18:00:00Z",
        )
        self.assertEqual(code, 1)
        self.assertEqual(
            summary["duplicates"],
            [{"channel": "coordinator", "fact_key": "f9:proj-1:sess-2",
              "deliveries": ["2026-11-29T17:00:00Z sent", "2026-11-29T18:01:00Z sent",
                             "2026-11-29T18:02:00Z recovered"]}],
        )
        self.assertEqual((summary["deliveries"], summary["without_fact_key"], summary["unreadable_lines"]), (4, 1, 1))

    def test_a_resend_after_the_deploy_of_a_fact_delivered_before_it_is_a_duplicate(self) -> None:
        # The old code delivered at 17:00, the deploy was at 18:00, the new code lost the
        # mark and delivered again at 18:01: after --since each key shows up only once.
        code, summary = self._run(
            [
                _event("2026-11-29T17:00:00Z", "sent", "f9:proj-1:sess-2"),
                _event("2026-11-29T17:05:00Z", "notified_david", "f4:proj-1:sess-1:2026-11-29T16:00:00Z"),
                _event("2026-11-29T18:01:00Z", "sent", "f9:proj-1:sess-2"),
                _event("2026-11-29T18:01:00Z", "notified_david", "f4:proj-1:sess-1:2026-11-29T16:00:00Z"),
                _event("2026-11-29T18:02:00Z", "sent", "f1:proj-1:sess-2:2026-11-29T18:00:00Z"),
            ],
            "2026-11-29T18:00:00Z",
        )
        self.assertEqual(code, 1)
        self.assertEqual(
            summary["duplicates"],
            [
                {"channel": "coordinator", "fact_key": "f9:proj-1:sess-2",
                 "deliveries": ["2026-11-29T17:00:00Z sent", "2026-11-29T18:01:00Z sent"]},
                {"channel": "david", "fact_key": "f4:proj-1:sess-1:2026-11-29T16:00:00Z",
                 "deliveries": ["2026-11-29T17:05:00Z notified_david", "2026-11-29T18:01:00Z notified_david"]},
            ],
        )

    def test_two_deliveries_before_since_are_not_this_deploy(self) -> None:
        code, summary = self._run(
            [
                _event("2026-11-29T16:00:00Z", "sent", "f9:proj-1:sess-2"),
                _event("2026-11-29T17:00:00Z", "sent", "f9:proj-1:sess-2"),
                _event("2026-11-29T18:01:00Z", "sent", "f9:proj-1:sess-3"),
            ],
            "2026-11-29T18:00:00Z",
        )
        self.assertEqual((code, summary["duplicates"], summary["deliveries"]), (0, [], 1))

    def test_a_telegram_retried_after_it_was_delivered_is_a_duplicate(self) -> None:
        code, summary = self._run(
            [
                _event("2026-11-29T18:01:00Z", "notified_david", "f5:proj-1:2026-11-29T15:00:00Z:0"),
                _event("2026-11-29T18:02:00Z", "david_retry_sent", "f5:proj-1:2026-11-29T15:00:00Z:0"),
            ],
            "2026-11-29T18:00:00Z",
        )
        self.assertEqual(code, 1)
        self.assertEqual(summary["duplicates"][0]["channel"], "david")

    def test_the_events_of_a_replayed_scenario_have_no_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scenario = generate(7)
            run_segment(scenario, Workspace(Path(tmp)), 0, len(scenario.steps))
            events = (Path(tmp) / "state" / "events.jsonl").read_text(encoding="utf-8").splitlines()
        summary = dup_sends.find_duplicates(events, dup_sends.parse_ts("2026-01-01T00:00:00Z"))
        self.assertGreater(summary["deliveries"], 0)
        self.assertEqual(summary["duplicates"], [])


class TestRedactState(unittest.TestCase):
    def _write_machine(self, root: Path) -> None:
        key = "f2b:client-shop:pr12:9f8e7d6c5b4a:passing"
        state = {
            "version": 1,
            "sent_keys": {
                key: {"status": "sent", "updated_at": "2026-11-29T10:00:00Z",
                      "client_message_id": fact_client_message_id(key), "orch_id": "client-shop-1",
                      "nota": "llamar a la tienda"},
                "cli_drift:Real-Laptop.local:0.15.3:ao review ls client-shop-4 --json": {
                    "status": "sent", "updated_at": "2026-11-29T10:00:00Z", "target": "david",
                    "kind": "cli_contract_error"},
            },
            "unanswered_streak": {"client-shop": 1},
            "pending_david_alerts": [{"fact_key": key, "text": "PR de la tienda", "queued_at":
                                      "2026-11-29T10:00:00Z", "kind": "F2_ci_done", "project_id": "client-shop"}],
        }
        foto = {
            "schema_version": 1, "machine": "Real-Laptop.local", "ao_version": "0.15.3",
            "captured_at": "2026-11-29T10:00:00Z",
            "projects": [{"id": "client-shop", "github_repo": "someone/client-shop-web"}],
            "sessions": [{"id": "client-shop-4", "project_id": "client-shop", "role": "worker",
                          "status": "working", "activity": "idle", "is_terminated": False,
                          "last_activity_at": "2026-11-29T09:59:00Z", "updated_at": "2026-11-29T09:59:00Z",
                          "pr_numbers": [12], "activity_detail": None}],
            "reviews": [], "open_prs": [], "gh_errors": ["gh failed for someone/client-shop-web"],
        }
        root.mkdir(parents=True)
        (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (root / "last_foto.json").write_text(json.dumps(foto), encoding="utf-8")
        (root / "silence.json").write_text(json.dumps({"version": 1, "entries": {}}), encoding="utf-8")

    def test_ids_text_and_machine_go_and_the_cid_follows_the_new_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "src", Path(tmp) / "dst"
            self._write_machine(src)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = redact_state.main([str(src), str(dst), "machine-test"])
            summary = json.loads(out.getvalue())
            blob = "".join((dst / n).read_text(encoding="utf-8") for n in ("state.json", "last_foto.json"))
            state = json.loads((dst / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(code, 0)
        self.assertEqual((summary["leaks"], summary["non_neutral"]), (0, []))
        for original in ("client-shop", "Real-Laptop", "someone", "tienda", "9f8e7d6c5b4a"):
            self.assertNotIn(original, blob)
        self.assertEqual(
            sorted(state["sent_keys"]),
            ["cli_drift:machine-test:0.15.3:ao review ls sess-1 --json", "f2b:proj-1:pr12:sha-1:passing"],
        )
        entry = state["sent_keys"]["f2b:proj-1:pr12:sha-1:passing"]
        self.assertEqual(entry["client_message_id"], fact_client_message_id("f2b:proj-1:pr12:sha-1:passing"))
        self.assertEqual((entry["orch_id"], entry["nota"]), ("sess-2", "<redactado>"))

    def test_a_rejected_output_is_never_written_nor_printed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "src", Path(tmp) / "dst"
            self._write_machine(src)
            state = json.loads((src / "state.json").read_text(encoding="utf-8"))
            state["unanswered_streak"]["comentario"] = "pedido urgente de la tienda"
            (src / "state.json").write_text(json.dumps(state), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = redact_state.main([str(src), str(dst), "machine-test"])
            self.assertEqual(code, 1)
            self.assertFalse(dst.exists())
        printed = out.getvalue()
        summary = json.loads(printed)
        self.assertEqual(summary["written"], False)
        # The key is a project id for the redactor, so it gets an alias; the text is refused.
        self.assertEqual(summary["non_neutral"], ["state.json: $.unanswered_streak.proj-2 = <rechazado>"])
        self.assertNotIn("comentario", printed)
        self.assertNotIn("tienda", printed)

    def test_a_turn_and_a_report_keep_one_alias_across_state_and_foto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "src", Path(tmp) / "dst"
            self._write_machine(src)
            state = json.loads((src / "state.json").read_text(encoding="utf-8"))
            foto = json.loads((src / "last_foto.json").read_text(encoding="utf-8"))
            state["sent_keys"] = {
                "f7:client-shop:client-shop-4:turn-abc123": {"status": "sent", "updated_at": "2026-11-29T10:00:00Z"},
                "f8:client-shop:client-shop-4:report-xyz789": {"status": "sent", "updated_at": "2026-11-29T10:00:00Z"},
            }
            state["pending_david_alerts"] = []
            foto["sessions"][0]["last_turn"] = {"id": "turn-abc123", "state": "failed",
                                                "started_at": "2026-11-29T09:00:00Z"}
            foto["pending_reports"] = [{"id": "report-xyz789", "session_id": "client-shop-4",
                                        "project_id": "client-shop", "state": "done",
                                        "created_at": "2026-11-29T09:30:00Z"}]
            (src / "state.json").write_text(json.dumps(state), encoding="utf-8")
            (src / "last_foto.json").write_text(json.dumps(foto), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(redact_state.main([str(src), str(dst), "machine-test"]), 0)
            keys = sorted(json.loads((dst / "state.json").read_text(encoding="utf-8"))["sent_keys"])
            redacted = json.loads((dst / "last_foto.json").read_text(encoding="utf-8"))
        self.assertEqual(keys, ["f7:proj-1:sess-1:turn-1", "f8:proj-1:sess-1:rpt-1"])
        self.assertEqual(redacted["sessions"][0]["last_turn"]["id"], "turn-1")
        self.assertEqual(redacted["pending_reports"][0]["id"], "rpt-1")

    def test_a_key_prefix_it_does_not_know_stops_the_tool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            src.mkdir()
            (src / "state.json").write_text(json.dumps({"sent_keys": {"brand_new:client-shop:x": {}}}))
            with self.assertRaises(SystemExit):
                redact_state.redact_dir(src, Path(tmp) / "dst", "machine-test")


class TestReplayDiffGuards(unittest.TestCase):
    def test_a_reversal_that_needs_export_v1_says_so_instead_of_running(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = replay_diff.main(["--base", "c46fabe", "--seeds", "1", "--reverse", "3", "--variant", "a"])
        self.assertEqual(code, replay_diff.EXIT_NEEDS_LATER_PR)
        self.assertIn("requiere PR5", out.getvalue())

    def test_a_round_trip_through_pr4_needs_its_merge(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = replay_diff.main(["--base", "c46fabe", "--seeds", "1", "--reverse", "3", "--variant", "d"])
        self.assertEqual(code, replay_diff.EXIT_NEEDS_LATER_PR)
        self.assertIn("requiere PR4", out.getvalue())

    def test_first_difference_names_the_tick(self) -> None:
        self.assertIsNone(replay_diff.first_difference([{"a": 1}], [{"a": 1}]))
        self.assertEqual(replay_diff.first_difference([{"a": 1}, {"b": 1}], [{"a": 1}, {"b": 2}]), 1)
        self.assertEqual(replay_diff.first_difference([{"a": 1}], [{"a": 1}, {"b": 2}]), 1)


GOLDEN_DIR = TESTS_DIR / "replay" / "golden"


def _golden(seed: int) -> dict:
    return json.loads((GOLDEN_DIR / f"seed-{seed:03d}.json").read_text(encoding="utf-8"))


class TestOnlyAProvenB4IsDeclared(unittest.TestCase):
    """`b4_difference` accepts B4 and nothing riding along with it."""

    def test_the_recorded_b4_seed_is_accepted(self) -> None:
        golden = _golden(3)
        self.assertEqual(golden["expected_diff"], "B4")
        self.assertTrue(replay_diff.b4_difference(golden["ticks"], golden["head_ticks"]))

    def test_a_regression_in_another_tick_of_a_b4_seed_is_not_b4(self) -> None:
        golden = _golden(3)
        head = json.loads(json.dumps(golden["head_ticks"]))
        later = next(i for i, tick in enumerate(head) if i > 3 and tick.get("sends"))
        head[later]["sends"] = head[later]["sends"][1:]
        self.assertFalse(replay_diff.b4_difference(golden["ticks"], head))

    def test_a_lost_send_in_the_escalation_tick_is_not_b4(self) -> None:
        base = [{"tick": 0, "status": "ok", "hechos": 3,
                 "sends": [["sess-9", "c" * 24, "[TIMBRE] F1_worker_idle (proj-2): x"]],
                 "telegrams": [f"Timbre en m, proyecto proj-1.\n{replay_diff.ESCALATION_MARK} después de 2"] * 2}]
        head = [dict(base[0], sends=[], telegrams=base[0]["telegrams"][:1])]
        self.assertFalse(replay_diff.b4_difference(base, head))
        head_ok = [dict(base[0], telegrams=base[0]["telegrams"][:1])]
        self.assertTrue(replay_diff.b4_difference(base, head_ok))

    def test_a_trace_without_a_doubled_escalation_is_never_b4(self) -> None:
        golden = _golden(17)
        head = json.loads(json.dumps(golden["ticks"]))
        head[13].pop("sends", None)
        self.assertFalse(replay_diff.b4_difference(golden["ticks"], head))


def _mutated_tree(root: Path, old: str, new: str, count: int = 1, module: str = "dispatch.py") -> Path:
    """A copy of this checkout's timbre/ with one edit: a head that regresses on purpose."""
    import shutil

    shutil.copytree(ROOT / "timbre", root / "timbre", ignore=shutil.ignore_patterns("__pycache__"))
    target = root / "timbre" / module
    text = target.read_text(encoding="utf-8")
    assert text.count(old) == count, (old, text.count(old))
    target.write_text(text.replace(old, new), encoding="utf-8")
    return root


class TestReplayDiffSeesRegressions(unittest.TestCase):
    """End to end through `main`: the base is this checkout, the head a mutated copy."""

    def _diff(self, head: Path, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = replay_diff.main(["--base-tree", str(ROOT), "--head", str(head), *extra])
        return code, out.getvalue()

    def test_the_lost_f2b_of_seed_17_is_an_undeclared_difference(self) -> None:
        # Seed 17 had a full gh page at tick 4; the old tool called anything after it B7.
        with tempfile.TemporaryDirectory() as tmp:
            head = _mutated_tree(Path(tmp), "                paused_project_ids=frozenset(blocked_pids),\n",
                                 "                paused_project_ids=frozenset(),\n")
            code, output = self._diff(head, "--seed-list", "17")
        self.assertEqual(code, replay_diff.EXIT_DIFF)
        self.assertIn("semilla 17: DISTINTA en el tick 13", output)
        self.assertNotIn("esperada", output)

    def test_a_23_hex_cid_after_a_cut_migration_is_undeclared_in_every_seed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            head = _mutated_tree(Path(tmp), "hexdigest()[:24]", "hexdigest()[:23]", module="keys.py")
            code, output = self._diff(head, "--seed-list", "17,24,43", "--cut-migration", "5")
        self.assertEqual(code, replay_diff.EXIT_DIFF)
        for seed in (17, 24, 43):
            self.assertRegex(output, rf"semilla {seed}: DISTINTA en el tick \d+")
        self.assertIn("3 semillas, 3 con diferencias no declaradas", output)


if __name__ == "__main__":
    unittest.main()
