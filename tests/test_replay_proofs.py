"""Proofs that a difference between two replay traces is a known, declared change.

`tools/replay_diff.py` compares the ticks and calls `declared_difference`; this module
keeps the proofs themselves (B4, textos, dry_run_after_wake, F2b-silencio and sticky)
so the CLI and its `state.json` comparison stay together. Nothing here runs a
scenario: every function reads two traces and, when it needs one, the evidence that
travels beside them.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))


def _load_tool(name: str):
    spec = importlib.util.spec_from_file_location(f"tool_{name}", ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


replay_diff = _load_tool("replay_diff")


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


class TestOnlyAProvenStickyIsDeclared(unittest.TestCase):
    """`sticky_difference` accepts the pruned nonstd keys and nothing riding along."""

    F1 = "f1:proj-1:sess-1:2026-11-20T00:00:00Z"
    NONSTD = "nonstd:machine:sess-2:waiting_input"
    QUIET = {"tick": 0, "status": "ok", "hechos": 0}
    HELD = {"tick": 1, "status": "ok", "hechos": 1, "state": {"sent-": [F1, NONSTD]}}

    def _head(self, sent_minus: list[str]) -> list[dict]:
        return [self.QUIET, {**self.HELD, "state": {"sent-": sent_minus}}]

    def test_the_pruned_nonstd_key_is_declared(self) -> None:
        self.assertEqual(
            replay_diff.declared_difference([self.QUIET, self.HELD], self._head([self.F1])),
            "sticky",
        )

    def test_everything_else_is_not_sticky(self) -> None:
        for name, head in (
            ("a lost non-nonstd key", self._head([self.NONSTD])),
            ("an added key", self._head([self.F1, self.NONSTD, "nonstd:other"])),
            ("another state change", [self.QUIET, {**self.HELD, "state": {
                "sent-": [self.F1], "sent+": {"f1:x": ["sent", "c"]}}}]),
        ):
            with self.subTest(name=name):
                self.assertIsNone(replay_diff.declared_difference([self.QUIET, self.HELD], head))

    def test_multiple_pruned_ticks_are_declared_and_an_unrelated_second_tick_is_not(self) -> None:
        base = [self.QUIET, self.HELD, {**self.HELD, "tick": 2, "state": {"sent-": [self.F1, self.NONSTD]}}]
        head = [self.QUIET, self._head([self.F1])[1], {**self.HELD, "tick": 2, "state": {"sent-": [self.F1]}}]
        self.assertEqual(replay_diff.declared_difference(base, head), "sticky")
        unrelated = [self.QUIET, self._head([self.F1])[1], {**self.HELD, "tick": 2, "status": "busy", "state": {"sent-": [self.F1]}}]
        self.assertIsNone(replay_diff.declared_difference(base, unrelated))


class TestOnlyAProvenBalancePriorityIsDeclared(unittest.TestCase):
    """`balance_priority` accepts a balance that dropped an adopted hour and nothing else."""

    PRIOR_WAIT = {
        "kind": "balance",
        "source_turn_id": "turn-13",
        "probe_seq": 0,
        "next_check": "2026-11-20T15:12:40Z",
        "resume_at": None,
        "notice_pending": False,
    }
    PRIOR = {
        "tick": 7,
        "at": "2026-11-20T15:00:00Z",
        "status": "ok",
        "hechos": 1,
        "state": {
            "quota": {"proj-2": PRIOR_WAIT},
            "silence": {"proj-2": "orch_unresponsive_2_alerts"},
            "streak": {"proj-1": 0, "proj-2": 0},
        },
    }
    BASE_WAIT = {
        "kind": "balance",
        "source_turn_id": "turn-13",
        "probe_seq": 0,
        "next_check": "2026-11-25T12:02:00Z",
        "resume_at": "2026-11-25T12:02:00Z",
        "notice_pending": False,
    }
    HEAD_WAIT = {
        **BASE_WAIT,
        "next_check": "2026-11-20T15:12:40Z",
        "resume_at": None,
    }

    def _pair(
        self,
        *,
        tick: int = 8,
        at: str = "2026-11-25T11:45:00Z",
        base_wait: dict | None = None,
        head_wait: dict | None = None,
        base_hechos: int = 2,
        head_hechos: int = 3,
    ) -> tuple[list[dict], list[dict]]:
        base = {
            "tick": tick,
            "at": at,
            "status": "ok",
            "hechos": base_hechos,
            "state": {
                "quota": {"proj-2": dict(base_wait or self.BASE_WAIT)},
                "silence": {"proj-2": "orch_unresponsive_2_alerts"},
                "streak": {"proj-1": 0, "proj-2": 0},
            },
        }
        head = json.loads(json.dumps(base))
        head["hechos"] = head_hechos
        head["state"]["quota"]["proj-2"] = dict(head_wait or self.HEAD_WAIT)
        return (
            [json.loads(json.dumps(self.PRIOR)), base],
            [json.loads(json.dumps(self.PRIOR)), head],
        )

    def test_the_balance_that_dropped_its_hour_is_declared(self) -> None:
        base, head = self._pair()
        self.assertEqual(replay_diff.declared_difference(base, head), "saldo-gana")
        self.assertTrue(replay_diff.balance_priority(base, head))

    def test_a_cadence_that_adds_no_fact_is_the_same_change(self) -> None:
        base, head = self._pair(at="2026-11-20T15:00:00Z", head_hechos=2)
        self.assertEqual(replay_diff.declared_difference(base, head), "saldo-gana")

    def test_each_tick_may_move_only_its_quota_and_the_fact_its_cadence_adds(self) -> None:
        base, head = self._pair()
        later_base, later_head = self._pair(
            tick=9, at="2026-11-25T15:03:00Z", head_hechos=2
        )
        self.assertEqual(
            replay_diff.declared_difference(base + later_base[1:], head + later_head[1:]),
            "saldo-gana",
        )

    def test_an_earlier_deadline_than_the_incident_had_is_not_this(self) -> None:
        # This keeps the base's hour and the same fact the earlier cadence adds, so
        # only the deadline the incident already had can reject it.
        base, _ = self._pair()
        _, head = self._pair(
            head_wait={**self.HEAD_WAIT, "next_check": "2020-01-01T00:00:00Z"}
        )
        self.assertFalse(replay_diff.balance_priority(base, head))

    def test_a_balance_incident_that_opens_on_the_differing_tick_is_not_this(self) -> None:
        base, head = self._pair()
        for trace in (base, head):
            trace[0]["state"]["quota"].clear()
        self.assertFalse(replay_diff.balance_priority(base, head))

    def test_everything_else_is_not_this(self) -> None:
        base, head = self._pair()
        for name, mutate in (
            ("a send", lambda tick: tick.setdefault("sends", []).append(
                ["sess-1", "c" * 24, "[TIMBRE] Q_quota_back (proj-2): prueba"])),
            ("a telegram", lambda tick: tick.setdefault("telegrams", []).append("Timbre en m.")),
            ("the status", lambda tick: tick.__setitem__("status", "busy")),
            ("another state field", lambda tick: tick["state"].__setitem__("streak", {"proj-1": 1})),
            ("one fact too many", lambda tick: tick.__setitem__("hechos", 4)),
            ("a lost fact", lambda tick: tick.__setitem__("hechos", 1)),
        ):
            with self.subTest(name=name):
                changed = json.loads(json.dumps(head))
                mutate(changed[1])
                self.assertFalse(replay_diff.balance_priority(base, changed))

    def test_a_wait_that_is_not_the_same_balance_incident_is_not_this(self) -> None:
        base, head = self._pair()
        for name, wait in (
            ("the head is not a balance", {**self.HEAD_WAIT, "kind": "quota_with_time"}),
            ("the base kept no hour", {**self.BASE_WAIT, "resume_at": None}),
            ("another source turn", {**self.HEAD_WAIT, "source_turn_id": "turn-99"}),
            ("another probe", {**self.HEAD_WAIT, "probe_seq": 1}),
            ("the same next touch", {**self.HEAD_WAIT, "next_check": self.BASE_WAIT["next_check"]}),
            ("a later next touch", {**self.HEAD_WAIT, "next_check": "2026-11-25T12:30:00Z"}),
        ):
            with self.subTest(name=name):
                _, changed = self._pair(head_wait=wait)
                self.assertFalse(replay_diff.balance_priority(base, changed))

    def test_a_project_added_or_removed_is_not_this(self) -> None:
        base, head = self._pair()
        changed = json.loads(json.dumps(head))
        changed[1]["state"]["quota"]["proj-3"] = dict(self.HEAD_WAIT)
        self.assertFalse(replay_diff.balance_priority(base, changed))
        removed = json.loads(json.dumps(base))
        removed[1]["state"]["quota"].clear()
        self.assertFalse(replay_diff.balance_priority(removed, head))

    def test_a_second_tick_that_moves_something_else_is_not_this(self) -> None:
        base, head = self._pair()
        later = {"tick": 9, "at": "2026-11-25T15:03:00Z", "status": "ok", "hechos": 1}
        base.append(later)
        head.append({**later, "status": "busy"})
        self.assertFalse(replay_diff.balance_priority(base, head))

    def test_no_difference_is_not_this(self) -> None:
        base, _ = self._pair()
        self.assertFalse(replay_diff.balance_priority(base, json.loads(json.dumps(base))))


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
            old = "if pid in self.escalated or pid in self.silenced_at_start:"
            self.assertEqual(text.count(old), 1)
            delivery.write_text(
                text.replace(
                    old,
                    'if (pid in self.escalated or pid in self.silenced_at_start) '
                    'and "F2_ci_done" not in action.kind_label:',
                ),
                encoding="utf-8",
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = replay_diff.main(["--base-tree", str(ROOT), "--head", str(leak),
                                         "--seed-list", "25,327"])
            self.assertEqual(code, replay_diff.EXIT_DIFF, out.getvalue())
            self.assertIn("2 semillas, 2 con diferencias no declaradas", out.getvalue())

    def test_the_spanish_f2b_is_declared_and_a_bent_one_is_not(self) -> None:
        spanish = 'f"PR #{pr_number} en {head_sha[:8]}: CI terminó {_CI_DONE[ci_state]}"'
        with tempfile.TemporaryDirectory() as tmp:
            english = _mutated_tree(Path(tmp) / "en", spanish,
                                    'f"PR #{pr_number} CI pending -> {ci_state} on {head_sha[:8]}"',
                                    module="texts.py")
            bent = _mutated_tree(Path(tmp) / "bent", '"passing": "con éxito", "failing": "con fallo"',
                                 '"passing": "con fallo", "failing": "con éxito"', module="texts.py")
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


class TestOnlyAProvenRehearsalDifferenceIsDeclared(unittest.TestCase):
    """`B4-dry` and `cuota-dry` accept the two PR1 rehearsals and nothing else."""

    QUIET = {"tick": 0, "at": "2026-12-06T10:00:00Z", "status": "ok", "hechos": 0}
    CUOTA = (
        "Se acabó la cuota en proj-1 (Timbre en m).\n"
        "Retomo solo a las 11:06 Vancouver. No necesitas hacer nada."
    )
    F1 = "[TIMBRE] F1_worker_idle (proj-1): 700s sin actividad. Lee el último reporte."

    def _tick(self, **fields: object) -> dict:
        tick: dict = {
            "tick": 1,
            "at": "2026-12-06T10:10:00Z",
            "dry_run": True,
            "status": "ok",
            "hechos": 2,
            "state": {"silence": {"proj-1": "manual"}},
        }
        tick.update(fields)
        return tick

    def _pair(self, base: dict, head: dict) -> tuple[list, list]:
        return [self.QUIET, base], [self.QUIET, head]

    def test_the_rehearsal_that_escalates_once_is_b4_dry(self) -> None:
        base, head = self._pair(
            self._tick(dry={"escalations": ["proj-1", "proj-1"]}),
            self._tick(dry={"escalations": ["proj-1"]}),
        )
        self.assertEqual(replay_diff.declared_difference(base, head), "B4-dry")

    def test_a_second_rehearsal_that_escalates_once_is_the_same_change(self) -> None:
        base, head = self._pair(
            self._tick(dry={"escalations": ["proj-1", "proj-1"]}),
            self._tick(dry={"escalations": ["proj-1"]}),
        )
        later = {"tick": 2, "at": "2026-12-06T10:11:00Z", "status": "ok", "hechos": 2}
        base.append({**later, "dry_run": True, "dry": {"escalations": ["proj-2", "proj-2"]}})
        head.append({**later, "dry_run": True, "dry": {"escalations": ["proj-2"]}})
        self.assertEqual(replay_diff.declared_difference(base, head), "B4-dry")

    def test_a_rehearsal_that_still_escalates_twice_is_not_b4_dry(self) -> None:
        base, head = self._pair(
            self._tick(dry={"escalations": ["proj-1", "proj-1"]}),
            self._tick(dry={"escalations": ["proj-1", "proj-1"]}),
        )
        self.assertIsNone(replay_diff.declared_difference(base, head))

    def test_a_rehearsal_that_escalates_a_third_project_is_not_b4_dry(self) -> None:
        base, head = self._pair(
            self._tick(dry={"escalations": ["proj-1", "proj-1"]}),
            self._tick(dry={"escalations": ["proj-1", "proj-2"]}),
        )
        self.assertIsNone(replay_diff.declared_difference(base, head))

    def test_a_real_tick_that_escalates_once_is_not_b4_dry(self) -> None:
        base, head = self._pair(
            {**self._tick(), "dry_run": False, "telegrams": ["uno", "uno"]},
            {**self._tick(), "dry_run": False, "telegrams": ["uno"]},
        )
        self.assertIsNone(replay_diff.declared_difference(base, head))

    def test_a_b4_dry_that_also_loses_a_telegram_is_not_this(self) -> None:
        base, head = self._pair(
            self._tick(dry={"escalations": ["proj-1", "proj-1"], "telegrams": [self.CUOTA]}),
            self._tick(dry={"escalations": ["proj-1"]}),
        )
        self.assertIsNone(replay_diff.declared_difference(base, head))

    def test_the_rehearsal_that_drops_the_silenced_provider_notice_is_cuota_dry(self) -> None:
        base, head = self._pair(
            self._tick(dry={"telegrams": [self.CUOTA]}),
            self._tick(),
        )
        self.assertEqual(replay_diff.declared_difference(base, head), "cuota-dry")

    def test_a_provider_notice_of_a_project_that_was_not_silenced_is_not_cuota_dry(self) -> None:
        base, head = self._pair(
            self._tick(dry={"telegrams": [self.CUOTA]}, state={"silence": {"proj-2": "manual"}}),
            self._tick(state={"silence": {"proj-2": "manual"}}),
        )
        self.assertIsNone(replay_diff.declared_difference(base, head))

    def test_a_dropped_notice_that_is_not_a_provider_entry_is_not_cuota_dry(self) -> None:
        base, head = self._pair(
            self._tick(dry={"telegrams": [self.F1]}),
            self._tick(),
        )
        self.assertIsNone(replay_diff.declared_difference(base, head))

    def test_an_announcement_the_head_added_is_not_cuota_dry(self) -> None:
        base, head = self._pair(
            self._tick(dry={"telegrams": [self.CUOTA]}),
            self._tick(dry={"telegrams": [self.F1]}),
        )
        self.assertIsNone(replay_diff.declared_difference(base, head))

    def test_a_real_telegram_lost_is_not_cuota_dry(self) -> None:
        base, head = self._pair(
            {**self._tick(), "dry_run": False, "telegrams": [self.CUOTA]},
            {**self._tick(), "dry_run": False},
        )
        self.assertIsNone(replay_diff.declared_difference(base, head))


if __name__ == "__main__":
    unittest.main()
