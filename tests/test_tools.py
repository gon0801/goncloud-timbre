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

from timbre.decide import fact_client_message_id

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
        from unittest import mock

        out = io.StringIO()
        with mock.patch.object(replay_diff, "has_export_v1", return_value=False), contextlib.redirect_stdout(out):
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

    def test_the_state_comparison_drops_only_the_declared_dead_fields(self) -> None:
        base = {
            "version": 1,
            "sent_keys": {},
            "hourly_sends": {"proj-1": ["2026-11-29T10:00:00Z"]},
            "quota_wait": {
                "proj-1": {
                    "since": "2026-11-29T10:00:00Z",
                    "tz_label": "sin hora",
                    "error_excerpt": "Usage limit reached",
                    "david_notified_at": None,
                }
            },
            "last_alert_check": {
                "proj-1": {
                    "orch_last_at": "2026-11-29T10:00:00Z",
                    "fact_key": "f1:proj-1:sess-1:2026-11-29T09:00:00Z",
                }
            },
        }
        head = {
            "version": 1,
            "sent_keys": {},
            "quota_wait": {"proj-1": {"since": "2026-11-29T10:00:00Z"}},
            "last_alert_check": {
                "proj-1": {"fact_key": "f1:proj-1:sess-1:2026-11-29T09:00:00Z"}
            },
        }
        raw_base, raw_head = json.dumps(base), json.dumps(head)
        self.assertIsNone(replay_diff.state_json_mismatch(raw_base, raw_head))

        # A head that still writes a declared dead field fails on its own.
        head["hourly_sends"] = {}
        self.assertIn("hourly_sends", replay_diff.state_json_mismatch(
            raw_base, json.dumps(head)
        ) or "")

        # Any real difference, or a missing file, is never equality.
        head.pop("hourly_sends")
        head["sent_keys"] = {"f1:proj-1:sess-1:x": {"status": "sent"}}
        self.assertIsNotNone(replay_diff.state_json_mismatch(raw_base, json.dumps(head)))
        self.assertIsNotNone(replay_diff.state_json_mismatch(raw_base, ""))
        self.assertIsNotNone(replay_diff.state_json_mismatch("", raw_base))

    def test_run_full_can_return_the_real_state_json(self) -> None:
        result = replay_diff.run_full(ROOT, 1, include_gaps=False, state_json=True)
        state_json = result["state_json"]
        self.assertIsInstance(state_json, str)
        self.assertTrue(state_json.strip(), "state.json came back empty")
        payload = json.loads(state_json)
        self.assertIn("sent_keys", payload)
        self.assertNotIn("hourly_sends", payload)
        self.assertEqual(replay_diff.head_dead_fields(state_json), [])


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


_EN_F2B = "[TIMBRE] F2_ci_done (proj-2): PR #430 CI pending -> passing on sha-1"
_ES_F2B = "[TIMBRE] F2_ci_done (proj-2): PR #430 en sha-1: CI terminó con éxito"
_F1 = "F1_worker_idle: 345s sin actividad. Lee el último reporte: ao session get sess-5 --transcript 20."


class TestOnlyProvenTextsAreDeclared(unittest.TestCase):
    """`declared_difference` calls a seed `textos` only when nothing but PR-ES text moved."""

    def _seed17(self) -> tuple[list, list]:
        golden = _golden(17)
        self.assertEqual(golden["expected_diff"], "textos")
        return golden["ticks"], json.loads(json.dumps(golden["head_ticks"]))

    def test_the_recorded_textos_seeds_are_accepted(self) -> None:
        for seed in (1, 17, 35, 45, 50):
            golden = _golden(seed)
            with self.subTest(seed=seed):
                self.assertEqual(replay_diff.declared_difference(golden["ticks"], golden["head_ticks"]), "textos")
                self.assertEqual(replay_diff.restore_texts(golden["ticks"], golden["head_ticks"]), golden["ticks"])

    def test_a_changed_cid_session_or_lost_send_is_not_textos(self) -> None:
        base, head = self._seed17()
        for field, mutate in (
            ("cid", lambda send: send.__setitem__(1, "0" * 24)),
            ("session", lambda send: send.__setitem__(0, "sess-9")),
        ):
            changed = json.loads(json.dumps(head))
            mutate(changed[13]["sends"][0])
            with self.subTest(field=field):
                self.assertIsNone(replay_diff.declared_difference(base, changed))
        lost = json.loads(json.dumps(head))
        lost[13]["sends"] = []
        self.assertIsNone(replay_diff.declared_difference(base, lost))

    def test_a_difference_outside_the_sends_is_not_textos(self) -> None:
        base, head = self._seed17()
        for name, mutate in (
            ("state", lambda tick: tick.setdefault("state", {}).setdefault("sent+", {}).update({"f9:x": ["sent", "c"]})),
            ("status", lambda tick: tick.__setitem__("status", "daemon_offline")),
            ("hechos", lambda tick: tick.__setitem__("hechos", tick["hechos"] + 1)),
            ("telegram", lambda tick: tick.setdefault("telegrams", []).append("Timbre en m, proyecto proj-2.")),
        ):
            changed = json.loads(json.dumps(head))
            mutate(changed[13])
            with self.subTest(name=name):
                self.assertIsNone(replay_diff.declared_difference(base, changed))
        self.assertIsNone(replay_diff.declared_difference(base, head + [head[-1]]))

    def test_another_facts_text_is_not_textos(self) -> None:
        base, head = self._seed17()
        index, send = next((i, s) for i, tick in enumerate(head) for s in tick.get("sends", [])
                           if s[2].startswith("[TIMBRE] F1_worker_idle"))
        send[2] = send[2].replace("sin actividad", "inactivo")
        self.assertIsNone(replay_diff.declared_difference(base, head), index)

    def test_a_spanish_text_that_loses_or_bends_a_datum_is_not_textos(self) -> None:
        self.assertTrue(replay_diff.text_only_change(_EN_F2B, _ES_F2B, "sess-3"))
        for name, head in (
            ("another PR", _ES_F2B.replace("#430", "#431")),
            ("PR as a prefix", _ES_F2B.replace("#430", "#4301")),
            ("no sha", _ES_F2B.replace(" en sha-1", "")),
            ("the opposite state", _ES_F2B.replace("con éxito", "con fallo")),
            ("unchanged English", _EN_F2B),
            ("another kind", _ES_F2B.replace("F2_ci_done", "F2_pr_approved")),
            ("another project", _ES_F2B.replace("(proj-2)", "(proj-3)")),
        ):
            with self.subTest(name=name):
                self.assertFalse(replay_diff.text_only_change(_EN_F2B, head, "sess-3"))
        stalled = "[TIMBRE] F3_review_stalled (proj-2): PR #431 review run-1 pending for 9932s"
        spanish = ("[TIMBRE] F3_review_stalled (proj-2): La revisión run-1 del PR #431 lleva 9932s "
                   "pendiente sin veredicto. Lanza otra con ao review trigger sess-5 --rerun o con otro revisor.")
        self.assertTrue(replay_diff.text_only_change(stalled, spanish, "sess-3"))
        self.assertFalse(replay_diff.text_only_change(stalled, spanish.replace("9932s", "9933s"), "sess-3"))
        self.assertFalse(replay_diff.text_only_change(stalled, spanish.replace("run-1 ", "run-12 "), "sess-3"))
        self.assertFalse(replay_diff.text_only_change(stalled, spanish.replace("pendiente", "en curso"), "sess-3"))

    def test_a_grouped_notice_may_change_only_its_f2b_part(self) -> None:
        def grouped(f1: str, f2b: str) -> str:
            return f"[TIMBRE] F1_worker_idle+F2_ci_done (proj-2): {f1}; F2_ci_done: {f2b}"

        en, es = _EN_F2B.split(": ", 1)[1], _ES_F2B.split(": ", 1)[1]
        self.assertTrue(replay_diff.text_only_change(grouped(_F1, en), grouped(_F1, es), "sess-3"))
        self.assertFalse(replay_diff.text_only_change(grouped(_F1, en), grouped(_F1.replace("345s", "346s"), es), "sess-3"))
        self.assertFalse(replay_diff.text_only_change(grouped(_F1, en), grouped(_F1, es)[: -len(es) - 14], "sess-3"))

    def test_an_action_that_points_elsewhere_is_not_textos(self) -> None:
        """Round 1, P1-1: every datum of the Spanish text, the action's too, is the base's."""
        def label(english: str, spanish: str) -> str | None:
            cid = "c" * 24
            base = [{"tick": 0, "status": "ok", "hechos": 1, "sends": [["sess-3", cid, english]]}]
            head = [dict(base[0], sends=[["sess-3", cid, spanish]])]
            return replay_diff.declared_difference(base, head)

        head = "d9281fe0a1b2c3d4e5f60718293a4b5c6d7e8f90"
        approved = "[TIMBRE] F2_pr_approved (proj-2): PR #600 approved on d9281fe0 with CI passing"
        merge = ("[TIMBRE] F2_pr_approved (proj-2): PR #600 aprobado sobre d9281fe0 con CI en verde. "
                 f"Intégralo con gh pr merge 600 --merge --match-head-commit {head}.")
        short = "[TIMBRE] F2_pr_approved (proj-2): PR #600 approved on sha-1 with CI passing"
        exact = ("[TIMBRE] F2_pr_approved (proj-2): PR #600 aprobado sobre sha-1 con CI en verde. "
                 "Intégralo con gh pr merge 600 --merge --match-head-commit sha-1.")
        no_ci = "[TIMBRE] F2_pr_approved (proj-2): PR #21 approved on 21cafeff with CI none"
        rules = ("[TIMBRE] F2_pr_approved (proj-2): PR #21 aprobado sobre 21cafeff y no tiene CI. "
                 "Pega en el PR la salida real de las pruebas e intégralo con gh pr merge 21 --merge "
                 "--match-head-commit 21cafeff00000000.")
        stalled = "[TIMBRE] F3_review_stalled (proj-2): PR #431 review run-1 pending for 9932s"
        rerun = ("[TIMBRE] F3_review_stalled (proj-2): La revisión run-1 del PR #431 lleva 9932s pendiente "
                 "sin veredicto. Lanza otra con ao review trigger sess-5 --rerun o con otro revisor.")
        for english, spanish in ((approved, merge), (short, exact), (no_ci, rules), (stalled, rerun)):
            self.assertEqual(label(english, spanish), "textos")

        for name, english, spanish in (
            ("merge of another PR", approved, merge.replace("gh pr merge 600", "gh pr merge 601")),
            ("merge of another head", approved, merge.replace(head, "e1f2a3b4c5d6e7f8")),
            ("an instruction added", approved, merge + " Luego despliega."),
            ("merge without its head", approved, merge.replace(f" --match-head-commit {head}", "")),
            ("sha-12 for sha-1 everywhere", short, exact.replace("sha-1", "sha-12")),
            ("sha-12 for sha-1 in the sentence", short, exact.replace("sobre sha-1", "sobre sha-12")),
            ("a merge without CI of another PR", no_ci, rules.replace("gh pr merge 21", "gh pr merge 22")),
            ("a merge without CI of another head", no_ci, rules.replace("21cafeff00000000", "e1f2a3b4c5d6")),
            ("a merge without CI that skips the test output", no_ci,
             rules.replace("Pega en el PR la salida real de las pruebas e intégralo", "Intégralo")),
            ("F3 names the coordinator it goes to", stalled, rerun.replace("trigger sess-5", "trigger sess-3")),
        ):
            with self.subTest(name=name):
                self.assertIsNone(label(english, spanish))

    def test_b4_and_textos_together_are_both_proven(self) -> None:
        escalation = f"Timbre en m, proyecto proj-1.\n{replay_diff.ESCALATION_MARK} después de 2"
        base = [{"tick": 0, "status": "ok", "hechos": 3, "sends": [["sess-9", "c" * 24, _EN_F2B]],
                 "telegrams": [escalation] * 2}]
        head = [dict(base[0], sends=[["sess-9", "c" * 24, _ES_F2B]], telegrams=[escalation])]
        self.assertEqual(replay_diff.declared_difference(base, head), "B4+textos")
        head[0]["sends"] = [["sess-9", "d" * 24, _ES_F2B]]
        self.assertIsNone(replay_diff.declared_difference(base, head))


class TestOnlyAProvenF2bAfterASilenceIsDeclared(unittest.TestCase):
    """`f2b_silence` accepts the F2b the silence ate and nothing riding along with it."""

    KEY = "f2b:proj-2:pr232:sha-1:failing"
    MESSAGE = "[TIMBRE] F2_ci_done (proj-2): PR #232 en sha-1: CI terminó con fallo"
    QUIET = {"tick": 0, "at": "2026-12-04T13:03:00Z", "status": "ok", "hechos": 1,
             "state": {"streak": {"proj-2": 0}}}
    # The CI finished while proj-2 was silenced: both ticks hold it and count it.
    HELD = {"tick": 1, "at": "2026-12-04T13:04:00Z", "status": "ok", "hechos": 2,
            "state": {"silence": {"proj-2": "manual"}, "streak": {"proj-2": 0}}}
    # Still silenced: the head derives the fact again, the base's edge is already gone.
    REPEAT = {"tick": 2, "at": "2026-12-04T13:05:00Z", "status": "ok", "hechos": 2,
              "state": {"silence": {"proj-2": "manual"}, "streak": {"proj-2": 0}}}
    REPEAT_HEAD = {**REPEAT, "hechos": 3}

    def _send(self, cid: str | None = None, message: str | None = None,
              session: str = "sess-3") -> list:
        return [session, cid or replay_diff._notice_cid(self.KEY), message or self.MESSAGE]

    def _sounds(self, send: list | None = None, **fields: object) -> dict:
        tick = {
            "tick": 3,
            "at": "2026-12-04T13:06:00Z",
            "status": "ok",
            "hechos": 1,
            "sends": [send if send is not None else self._send()],
            "state": {"sent+": {self.KEY: ["sent", replay_diff._notice_cid(self.KEY)]},
                      "streak": {"proj-2": 1}},
        }
        tick.update(fields)
        return tick

    def _base(self) -> list[dict]:
        return [self.QUIET, self.HELD, self.REPEAT,
                {"tick": 3, "at": "2026-12-04T13:06:00Z", "status": "ok", "hechos": 0,
                 "state": {"streak": {"proj-2": 0}}}]

    def _head(self, sounds: dict | None = None) -> list[dict]:
        return [self.QUIET, self.HELD, self.REPEAT_HEAD, sounds or self._sounds()]

    def _evidence(self, head_held: list[dict] | None = None) -> tuple[list, list]:
        base_held = [{}, {self.KEY: "suppressed_silenced"}, {}, {}]
        return base_held, head_held if head_held is not None else [
            {}, {self.KEY: "suppressed_silenced"}, {self.KEY: "suppressed_silenced"}, {}
        ]

    def test_the_f2b_that_outlived_a_silence_is_declared(self) -> None:
        self.assertEqual(
            replay_diff.declared_difference(self._base(), self._head(), None, self._evidence()),
            "F2b-silencio",
        )

    def test_the_fact_a_waiting_edge_derives_again_is_explained(self) -> None:
        # Nothing is sent: the head keeps counting the fact its kept edge derives and
        # the base stopped deriving it. That, and only that, may move.
        late = {"tick": 3, "at": "2026-12-04T13:06:00Z", "status": "ok", "hechos": 1,
                "state": {"silence": {"proj-2": "manual"}, "streak": {"proj-2": 0}}}
        base = [self.QUIET, self.HELD, self.REPEAT, late]
        head = [self.QUIET, self.HELD, self.REPEAT_HEAD, {**late, "hechos": 2}]
        held = {self.KEY: "suppressed_silenced"}
        self.assertEqual(
            replay_diff.declared_difference(
                base, head, None, ([{}, held, {}, {}], [{}, held, held, held])
            ),
            "F2b-silencio",
        )
        self.assertIsNone(
            replay_diff.declared_difference(base, head, None, ([{}, held, {}, {}], [{}, held, {}, {}])),
            "un tick que no conserva el borde no explica su hecho",
        )
        # Waiting-only: a fact only the head derived, that both runs never held.
        spurious = "f2b:proj-2:pr999:sha-1:passing"
        self.assertIsNone(
            replay_diff.declared_difference(
                base, head, None,
                ([{}, held, {}, {}],
                 [{}, held, {spurious: "suppressed_silenced"}, {spurious: "suppressed_silenced"}]),
            ),
            "una clave que la base nunca retuvo no es un borde que esperaba",
        )

    def test_without_the_kept_edges_nothing_is_declared(self) -> None:
        self.assertIsNone(replay_diff.declared_difference(self._base(), self._head()))
        self.assertIsNone(
            replay_diff.declared_difference(self._base(), self._head(), None, ([], []))
        )

    def test_a_notice_that_is_not_one_f2b_fact_is_not_this(self) -> None:
        other = "[TIMBRE] F3_review_cancelled (proj-2): La revisión run-1 del PR #232 falló."
        grouped = "[TIMBRE] F1_worker_idle+F2_ci_done (proj-2): 345s sin actividad.; " \
                  "F2_ci_done: PR #232 en sha-1: CI terminó con fallo"
        for name, send in (("another fact", self._send(message=other)),
                           ("a grouped notice", self._send(message=grouped))):
            with self.subTest(name=name):
                self.assertIsNone(
                    replay_diff.declared_difference(
                        self._base(), self._head(self._sounds(send=send)), None, self._evidence()
                    )
                )

    def test_the_notice_must_name_the_head_and_state_its_mark_carries(self) -> None:
        for name, send in (
            ("another head", self._send(message=self.MESSAGE.replace("sha-1", "sha-12"))),
            ("another state", self._send(message=self.MESSAGE.replace("con fallo", "con éxito"))),
            ("another PR", self._send(message=self.MESSAGE.replace("#232", "#233"))),
            ("another project", self._send(message=self.MESSAGE.replace("(proj-2)", "(proj-3)"))),
            ("another cid", self._send(cid="0" * 24)),
        ):
            with self.subTest(name=name):
                self.assertIsNone(
                    replay_diff.declared_difference(
                        self._base(), self._head(self._sounds(send=send)), None, self._evidence()
                    )
                )

    def test_the_base_must_be_the_one_that_lost_the_edge(self) -> None:
        base = self._base()
        base[0] = {**self.QUIET, "state": {"sent+": {self.KEY: ["sent", "c" * 24]},
                                          "streak": {"proj-2": 1}}}
        self.assertIsNone(
            replay_diff.declared_difference(base, self._head(), None, self._evidence())
        )

    def test_a_project_that_was_not_silenced_or_still_is_not_this(self) -> None:
        base = self._base()
        for index in (1, 2):
            base[index] = {**base[index], "state": {"streak": {"proj-2": 0}}}
        head = [self.QUIET, {**self.HELD, "state": {"streak": {"proj-2": 0}}},
                {**self.REPEAT_HEAD, "state": {"streak": {"proj-2": 0}}}, self._sounds()]
        self.assertIsNone(
            replay_diff.declared_difference(base, head, None, self._evidence()),
            "nunca estuvo en silencio",
        )
        still = {**self._sounds(), "state": {
            "sent+": {self.KEY: ["sent", replay_diff._notice_cid(self.KEY)]},
            "silence": {"proj-2": "manual"}, "streak": {"proj-2": 1}}}
        self.assertIsNone(
            replay_diff.declared_difference(self._base(), self._head(still), None, self._evidence()),
            "seguía en silencio cuando sonó",
        )

    def test_the_notice_needs_the_exact_key_held_before_it(self) -> None:
        """Correctly sized evidence that never held that key explains nothing."""
        other = "f2b:proj-2:pr233:sha-1:failing"
        for name, base_held, head_held in (
            ("nobody held it", [{}, {other: "suppressed_silenced"}, {}, {}],
             [{}, {other: "suppressed_silenced"}, {other: "suppressed_silenced"}, {}]),
            ("only the head held it", [{}, {}, {}, {}],
             [{}, {self.KEY: "suppressed_silenced"}, {self.KEY: "suppressed_silenced"}, {}]),
        ):
            with self.subTest(name=name):
                self.assertIsNone(replay_diff.declared_difference(
                    self._base(), self._head(), None, (base_held, head_held)))

    def test_a_delivery_mark_the_head_lost_is_not_this(self) -> None:
        base = self._base()
        base[3] = json.loads(json.dumps(base[3]))
        base[3]["state"]["sent+"] = {"f3a:proj-2:pr232:run-1": ["sent", "d" * 24]}
        self.assertIsNone(
            replay_diff.declared_difference(base, self._head(), None, self._evidence()),
            "la cabeza perdió una marca que la base escribió",
        )

    def test_anything_else_that_moves_is_not_this(self) -> None:
        for name, mutate in (
            ("a telegram", lambda tick: tick.setdefault("telegrams", []).append("Timbre en m.")),
            ("a recover", lambda tick: tick.setdefault("recovers", []).append(["sess-3", "c" * 24])),
            ("the status", lambda tick: tick.__setitem__("status", "busy")),
            ("a second fact counted", lambda tick: tick.__setitem__("hechos", 4)),
            ("the streak by two", lambda tick: tick["state"].__setitem__("streak", {"proj-2": 2})),
            ("the streak lost", lambda tick: tick["state"].__setitem__("streak", {"proj-2": 0})),
            ("a silence added", lambda tick: tick["state"].__setitem__(
                "silence", {"proj-2": "manual", "proj-3": "manual"})),
        ):
            with self.subTest(name=name):
                sounds = self._sounds()
                mutate(sounds)
                self.assertIsNone(
                    replay_diff.declared_difference(
                        self._base(), self._head(sounds), None, self._evidence()
                    )
                )

    def test_a_lost_or_duplicated_send_is_not_this(self) -> None:
        base = self._base()
        lost = self._head()
        lost[3] = {**lost[3], "sends": [], "state": {"streak": {"proj-2": 0}}}
        self.assertIsNone(replay_diff.declared_difference(base, lost, None, self._evidence()))
        twice = self._sounds()
        twice["sends"] = [self._send(), self._send()]
        self.assertIsNone(
            replay_diff.declared_difference(base, self._head(twice), None, self._evidence())
        )

    def test_a_delivery_mark_without_its_notice_is_not_this(self) -> None:
        sounds = {**self._sounds(), "sends": []}
        self.assertIsNone(
            replay_diff.declared_difference(self._base(), self._head(sounds), None, self._evidence())
        )


def _mutated_tree(root: Path, old: str, new: str, count: int = 1, module: str = "tick.py") -> Path:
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

    def test_an_f2b_the_edge_rule_loses_is_an_undeclared_difference(self) -> None:
        """The pre-PR-F2b row loses the fact the silence ate, and the net says so.

        Seed 25 leaves the edge waiting under a silence and seed 327 hears it once the
        silence is gone; with the old row both are lost. Neither is declared.
        """
        row = (
            '            kind="F2_ci_done",\n'
            '            targets=_TO_ORCH,\n'
            '            edge="baseline_ci",\n'
        )
        old_row = (
            row
            + '            keeps_edge_on=frozenset({HoldReason.QUOTA, HoldReason.NONSTANDARD,\n'
              '                                     Deferral.ORCH_BUSY, Deferral.SEND_ERROR,\n'
              '                                     Deferral.RECOVER_TRANSIENT}),'
        )
        with tempfile.TemporaryDirectory() as tmp:
            old = _mutated_tree(Path(tmp), row + "            keeps_edge_on=_EDGE_KEPT_ALWAYS,",
                                old_row, module="models.py")
            code, output = self._diff(old, "--seed-list", "25,327")
        self.assertEqual(code, replay_diff.EXIT_DIFF, output)
        self.assertIn("2 semillas, 2 con diferencias no declaradas", output)
        self.assertNotIn("esperada", output)

    def test_a_23_hex_cid_after_a_cut_migration_is_undeclared_in_every_seed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            head = _mutated_tree(Path(tmp), "hexdigest()[:24]", "hexdigest()[:23]", module="keys.py")
            code, output = self._diff(head, "--seed-list", "17,24,43", "--cut-migration", "5")
        self.assertEqual(code, replay_diff.EXIT_DIFF)
        for seed in (17, 24, 43):
            self.assertRegex(output, rf"semilla {seed}: DISTINTA en el tick \d+")
        self.assertIn("3 semillas, 3 con diferencias no declaradas", output)

    def test_the_first_head_tick_can_be_told_not_to_write(self) -> None:
        # P1-3: after a cut, the head's first tick may end without saving; the replay
        # still has to see the difference a real regression leaves.
        with tempfile.TemporaryDirectory() as tmp:
            head = _mutated_tree(Path(tmp), "hexdigest()[:24]", "hexdigest()[:23]", module="keys.py")
            code, output = self._diff(
                head, "--seed-list", "17", "--cut-migration", "5", "--no-write-first"
            )
        self.assertEqual(code, replay_diff.EXIT_DIFF)
        self.assertIn("semilla 17: DISTINTA", output)

    def test_the_f2b_that_outlived_a_silence_is_declared_and_a_leak_is_not(self) -> None:
        # The base is this checkout with PR-F2b's row given back: the same two seeds
        # then differ exactly by the F2b the silence ate (seed 25 keeps it waiting,
        # seed 327 hears it once the silence is gone).
        new_row = (
            '            kind="F2_ci_done",\n'
            '            targets=_TO_ORCH,\n'
            '            edge="baseline_ci",\n'
            '            keeps_edge_on=_EDGE_KEPT_ALWAYS,\n'
        )
        old_row = (
            '            kind="F2_ci_done",\n'
            '            targets=_TO_ORCH,\n'
            '            edge="baseline_ci",\n'
            '            keeps_edge_on=frozenset({HoldReason.QUOTA, HoldReason.NONSTANDARD,\n'
            '                                     Deferral.ORCH_BUSY, Deferral.SEND_ERROR,\n'
            '                                     Deferral.RECOVER_TRANSIENT}),\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            base = _mutated_tree(Path(tmp), new_row, old_row, module="models.py")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = replay_diff.main(["--base-tree", str(base), "--head", str(ROOT),
                                         "--seed-list", "25,327"])
            self.assertEqual(code, replay_diff.EXIT_SAME, out.getvalue())
            for seed in (25, 327):
                self.assertRegex(out.getvalue(),
                                 rf"semilla {seed}: distinta desde el tick \d+ "
                                 rf"\(diferencia esperada: F2b-silencio;")

        # A head that wakes a silenced project with it is not the change we declared:
        # the fact escapes the silence hold and the delivery check both.
        with tempfile.TemporaryDirectory() as tmp:
            leak = _mutated_tree(
                Path(tmp), "        if silenced(hecho.project_id):",
                '        if silenced(hecho.project_id) and hecho.kind != "F2_ci_done":',
                module="decide.py",
            )
            delivery = leak / "timbre" / "delivery.py"
            text = delivery.read_text(encoding="utf-8")
            old = 'if self.outlet.silenced(pid or ""):'
            self.assertEqual(text.count(old), 1)
            delivery.write_text(
                text.replace(old, 'if self.outlet.silenced(pid or "") '
                                  'and "F2_ci_done" not in kind_label:'),
                encoding="utf-8",
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = replay_diff.main(["--base-tree", str(ROOT), "--head", str(leak),
                                         "--seed-list", "25,327"])
            self.assertEqual(code, replay_diff.EXIT_DIFF, out.getvalue())
            self.assertIn("2 semillas, 2 con diferencias no declaradas", out.getvalue())

    def test_the_spanish_f2b_is_declared_and_a_bent_one_is_not(self) -> None:
        spanish = 'f"PR #{num} en {pr.head_sha[:8]}: CI terminó {_CI_DONE[pr.ci_state]}"'
        with tempfile.TemporaryDirectory() as tmp:
            english = _mutated_tree(Path(tmp) / "en", spanish,
                                    'f"PR #{num} CI pending -> {pr.ci_state} on {pr.head_sha[:8]}"',
                                    module="detector.py")
            bent = _mutated_tree(Path(tmp) / "bent", '"passing": "con éxito", "failing": "con fallo"',
                                 '"passing": "con fallo", "failing": "con éxito"', module="detector.py")
            outputs = {}
            for name, head in (("cabeza", ROOT), ("doblada", bent)):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = replay_diff.main(["--base-tree", str(english), "--head", str(head), "--seed-list", "6,13"])
                outputs[name] = (code, out.getvalue())
        code, output = outputs["cabeza"]
        self.assertEqual(code, replay_diff.EXIT_SAME, output)
        for seed in (6, 13):
            self.assertRegex(output, rf"semilla {seed}: distinta desde el tick \d+ \(diferencia esperada: textos;")
        code, output = outputs["doblada"]
        self.assertEqual(code, replay_diff.EXIT_DIFF, output)
        self.assertIn("2 semillas, 2 con diferencias no declaradas", output)


class TestOnlyAProvenDryRunAfterWakeIsDeclared(unittest.TestCase):
    """`dry_run_after_wake` accepts the §3.3 rehearsal difference and nothing else."""

    QUIET = {"tick": 0, "at": "2026-12-04T13:03:00Z", "status": "ok", "hechos": 0}
    TELEGRAM = "Timbre en m, proyecto proj-1.\nEl proyecto lleva más de 2 horas sin avance."
    SEND = ["sess-4", "c" * 24, "[TIMBRE] F7_turn_cut (proj-1): AO cortó el turno de sess-5"]

    def _dry(self, **fields: object) -> dict:
        tick = {
            "tick": 1,
            "at": "2026-12-04T13:04:00Z",
            "dry_run": True,
            "status": "ok",
            "hechos": 2,
            "telegrams": [self.TELEGRAM],
            "state": {"streak": {"proj-1": 2}, "silence": {"proj-2": "manual"}},
            "dry": {"escalations": ["proj-1"]},
        }
        tick.update(fields)
        return tick

    def _pair(self, base: dict | None = None, head: dict | None = None) -> tuple[list, list]:
        return (
            [self.QUIET, base if base is not None else self._dry()],
            [self.QUIET, head if head is not None else self._dry(dry={"sends": [self.SEND]})],
        )

    WOKEN = {"project_id": "proj-1", "orch_id": "sess-4"}

    def _evidence(
        self, base: list[dict] | None = None, head: list[dict] | None = None
    ) -> tuple[list, list]:
        """The per-tick wake confirmations of the two runs, the differing tick included."""
        base_wake = [self.WOKEN] if base is None else base
        head_wake = base_wake if head is None else head
        return ([[] , list(base_wake)], [[], list(head_wake)])

    def test_the_rehearsal_that_now_sends_instead_of_escalating_is_accepted(self) -> None:
        base, head = self._pair()
        self.assertEqual(
            replay_diff.declared_difference(base, head, self._evidence()), "dry_run_after_wake"
        )

    def test_the_base_own_announcements_are_kept_in_order(self) -> None:
        old = ["sess-1", "d" * 24, "[TIMBRE] F7_turn_cut (proj-9): AO cortó el turno de sess-7"]
        base, head = self._pair(base=self._dry(dry={"sends": [old], "escalations": ["proj-1"]}),
                                head=self._dry(dry={"sends": [old, self.SEND]}))
        self.assertEqual(
            replay_diff.declared_difference(base, head, self._evidence()), "dry_run_after_wake"
        )

    def test_the_claim_needs_the_confirmed_wake_of_that_tick(self) -> None:
        base, head = self._pair()
        self.assertIsNone(
            replay_diff.declared_difference(base, head),
            "sin evidencia no se declara nada",
        )
        self.assertIsNone(
            replay_diff.declared_difference(base, head, self._evidence(base=[], head=[])),
            "un tick sin despertar confirmado no explica la escalada que faltó",
        )
        self.assertIsNone(
            replay_diff.declared_difference(base, head, self._evidence(head=[])),
            "la base confirmó el despertar y la cabeza no",
        )

    def test_a_replacement_sent_somewhere_else_is_not_this(self) -> None:
        elsewhere = ["sess-9", "c" * 24, self.SEND[2]]
        base, head = self._pair(head=self._dry(dry={"sends": [elsewhere]}))
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))

    def test_a_difference_in_a_real_tick_is_never_this(self) -> None:
        real = self._dry()
        real.pop("dry_run")
        head = self._dry()
        head.pop("dry_run")
        head["dry"] = {"sends": [self.SEND]}
        base, head_trace = self._pair(base=real, head=head)
        self.assertIsNone(replay_diff.declared_difference(base, head_trace, self._evidence()))

    def test_a_send_for_a_project_that_did_not_escalate_is_not_this(self) -> None:
        other = ["sess-4", "e" * 24, "[TIMBRE] F7_turn_cut (proj-2): AO cortó el turno de sess-5"]
        base, head = self._pair(head=self._dry(dry={"sends": [other]}))
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))

    def test_a_duplicate_replacement_is_not_this(self) -> None:
        base, head = self._pair(head=self._dry(dry={"sends": [self.SEND, self.SEND]}))
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))

    def test_one_replacement_per_escalation_is_required(self) -> None:
        two = ["sess-4", "f" * 24, "[TIMBRE] F7_turn_cut (proj-1): AO cortó el turno de sess-5"]
        base, head = self._pair(
            base=self._dry(dry={"escalations": ["proj-1", "proj-1"]}),
            head=self._dry(dry={"sends": [self.SEND]}),
        )
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))
        base, head = self._pair(
            base=self._dry(dry={"escalations": ["proj-1", "proj-1"]}),
            head=self._dry(dry={"sends": [self.SEND, two]}),
        )
        self.assertEqual(
            replay_diff.declared_difference(base, head, self._evidence()), "dry_run_after_wake"
        )

    def test_an_escalation_without_a_replacement_is_not_this(self) -> None:
        # Two projects escalated, one replacement: the missing one is not explained.
        base, head = self._pair(
            base=self._dry(dry={"escalations": ["proj-1", "proj-2"]}),
            head=self._dry(dry={"sends": [self.SEND]}),
        )
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))

    def test_a_difference_in_the_telegrams_is_not_this(self) -> None:
        base, head = self._pair(
            head=self._dry(dry={"sends": [self.SEND]}, telegrams=[self.TELEGRAM, self.TELEGRAM])
        )
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))

    def test_a_base_without_an_escalation_is_not_this(self) -> None:
        base, head = self._pair(base=self._dry(dry={"sends": []}))
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))

    def test_a_head_that_still_escalates_is_not_this(self) -> None:
        base, head = self._pair(
            head=self._dry(dry={"sends": [self.SEND], "escalations": ["proj-1"]})
        )
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))

    def test_a_second_differing_tick_is_not_this(self) -> None:
        base, head = self._pair()
        base.append({"tick": 2, "at": "2026-12-04T13:05:00Z", "status": "ok", "hechos": 1})
        head.append({"tick": 2, "at": "2026-12-04T13:05:00Z", "status": "ok", "hechos": 2})
        evidence = ([[], [self.WOKEN], []], [[], [self.WOKEN], []])
        self.assertIsNone(replay_diff.declared_difference(base, head, evidence))

    def test_a_lost_announcement_of_the_base_is_not_this(self) -> None:
        old = ["sess-1", "d" * 24, "[TIMBRE] F7_turn_cut (proj-9): AO cortó el turno de sess-7"]
        base, head = self._pair(base=self._dry(dry={"sends": [old]}))
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))

    def test_a_send_added_to_a_real_send_list_is_not_this(self) -> None:
        base, head = self._pair(head=self._dry(sends=[self.SEND], dry={"sends": [self.SEND]}))
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))

    def test_a_real_tick_that_gained_a_send_is_not_this(self) -> None:
        base, head = self._pair(head=self._dry(dry={"sends": [self.SEND]}, status="busy"))
        self.assertIsNone(replay_diff.declared_difference(base, head, self._evidence()))


if __name__ == "__main__":
    unittest.main()
