"""The replay net inside the suite: 60 fixed seeds against traces recorded from c46fabe.

Each golden file under `tests/replay/golden/` holds the trace that `c46fabe` (the base
of wave 1) produced for one seed, recorded with

    python3 tools/replay_diff.py --base c46fabe --base-label c46fabe \
        --seed-list 1-24,26-51,114,118,147,184,190,216,293,319,335,366 --write-golden tests/replay/golden

This test regenerates each scenario, runs it in-process through `run_tick` and
compares the trace byte for byte. A seed whose behaviour changed on purpose after
c46fabe carries `expected_diff`, recorded only when
`tools/replay_diff.py::declared_difference` proves the label explains every difference,
and pins the head trace under `head_ticks`; the base trace stays next to it so the
difference can be read in review. There is no mask. The labels:
- `B4`: one escalation per project and tick (`b4_difference`).
- `textos`: the F2a, F2b, F3a and F3b summaries in Spanish (PR-ES). Nothing but the
  text of those facts changed: same sends, sessions, client_message_ids, keys, state
  and ticks (`restore_texts` gives the base's text back and must land on the base).
- `F2b-silencio`: the F2b edge outlives a silence or an escalation, like F9's and
  F7's (`f2b_silence`), proven with the F2b edges each tree kept. No seed of this set
  carries it: the seeds where the edge waits under a silence (25, 67, 91, 136, 209,
  327, ...) are outside the golden list, and the 500-seed net of `tools/replay_diff.py`
  is where the label is exercised, with `tests/test_tools.py` as its control. A golden
  recorded with it stores that evidence under `ci_held`.
- `sticky` (PR11): the sticky nonstandard marks the base pruned after the 7-day TTL
  (`sticky_difference`). The mark survives, so the head's `sent-` does not list it;
  every other field of that tick and every other tick is identical.
- `B4-dry` (PR1): a rehearsal escalated a project twice, as the base's real tick never
  did, because B4 read the silence only the real outlet writes; now both modes
  escalate once (`b4_dry`).
- `cuota-dry` (PR1): a rehearsal announced the provider entry notice of a silenced
  project, which the real tick dropped; now `decide` suppresses it in both modes
  (`quota_silenced_dry`). Seed 37 carries it.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from replay.harness import apply_op, dump_trace, run_scenario  # noqa: E402

_spec = importlib.util.spec_from_file_location("tool_replay_diff", TESTS_DIR.parent / "tools" / "replay_diff.py")
replay_diff = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(replay_diff)
from replay.scenarios import generate  # noqa: E402
from support.ao_world import AoWorld, WorldProject, WorldSession  # noqa: E402

GOLDEN_DIR = TESTS_DIR / "replay" / "golden"
# 1-51 but 25, plus the seeds round 1 of the review found catching regressions 1-50 miss
# (covered_idle, --only-project, quota supersedes, F4, F9 of ended workers, recover of
# a grouped notice, the wake boundary, the F2b of a paused project). The 2-6 day jump
# changed seed 293, so 319 now carries the check of F9 for ended workers.
EXTRA_SEEDS = (114, 118, 147, 184, 190, 216, 293, 319, 335, 366)
# Seed 25 is left out on purpose: B4 changes its tick 9 and, through the F5 it leaves
# waiting, the pruning of a later tick, so `b4_difference` cannot prove it and
# `--write-golden` refuses it. Seed 51 takes its place.
SEEDS = (*range(1, 25), *range(26, 52), *EXTRA_SEEDS)
DECLARED_DIFFS = {
    "B4",
    "textos",
    "B4+textos",
    "F2b-silencio",
    "F2b-silencio+textos",
    "sticky",
    "B4-dry",
    "cuota-dry",
}
RECORD_HINT = (
    "python3 tools/replay_diff.py --base c46fabe --base-label c46fabe "
    "--seed-list 1-24,26-51,114,118,147,184,190,216,293,319,335,366 --write-golden tests/replay/golden"
)

# What the seeds must exercise between them, so the net cannot thin out silently.
REQUIRED_INPUTS = {
    "cut", "cut_while_busy", "balance", "quota_with_time", "quota_unknown", "send_fail", "send_lost",
    "telegram_fail", "silence_add", "silence_rm", "only_project", "dry_run",
    "jump_over_7_days", "jump_days", "daemon_offline", "gh_fail", "orch_terminated",
    "waiting_input", "new_worker", "worker_terminated", "ci_done", "report_done",
}
REQUIRED_OUTCOMES = {
    "f1", "f2a", "f2b", "f3a", "f3b", "f4", "f5", "f5o", "f6", "f7", "f8", "f9",
    "qback", "quota_enter", "nonstd", "escalate_unresponsive",
    "recover", "queued_alert", "quota_wait", "escalation_silence", "pending_send",
    "status:daemon_offline", "dry_run_send", "dry_run_telegram",
}


def _load(seed: int) -> dict:
    return json.loads((GOLDEN_DIR / f"seed-{seed:03d}.json").read_text(encoding="utf-8"))


def _outcomes(trace: list[dict]) -> set[str]:
    seen: set[str] = set()
    for tick in trace:
        state = tick.get("state", {})
        for key, (status, _cid) in state.get("sent+", {}).items():
            seen.add(key.split(":", 1)[0])
            if status == "pending_send":
                seen.add("pending_send")
        if tick.get("recovers"):
            seen.add("recover")
        if state.get("queue"):
            seen.add("queued_alert")
        if state.get("quota"):
            seen.add("quota_wait")
        if tick.get("silenced"):
            seen.add("escalation_silence")
        if tick.get("dry", {}).get("sends"):
            seen.add("dry_run_send")
        if tick.get("dry", {}).get("telegrams"):
            seen.add("dry_run_telegram")
        seen.add(f"status:{tick.get('status')}")
    return seen


class TestReplayGolden(unittest.TestCase):
    """c46fabe's outward behaviour, seed by seed, must survive every refactor."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.goldens = {seed: _load(seed) for seed in SEEDS}
        cls.traces: dict[int, list[dict]] = {}
        for seed in SEEDS:
            with tempfile.TemporaryDirectory() as tmp:
                trace = run_scenario(generate(seed), Path(tmp))
            # Compare what was recorded: JSON in, JSON out.
            cls.traces[seed] = json.loads(dump_trace(trace))

    def test_every_golden_was_recorded_from_this_generator(self) -> None:
        for seed in SEEDS:
            with self.subTest(seed=seed):
                self.assertEqual(self.goldens[seed]["base"], "c46fabe")
                self.assertEqual(
                    self.goldens[seed]["scenario"],
                    generate(seed).sha256(),
                    f"the generator changed since the golden was recorded; re-record: {RECORD_HINT}",
                )

    def test_the_head_reproduces_every_recorded_trace(self) -> None:
        for seed in SEEDS:
            golden = self.goldens[seed]
            expected = golden["head_ticks"] if golden.get("expected_diff") else golden["ticks"]
            with self.subTest(seed=seed, expected_diff=golden.get("expected_diff")):
                got = self.traces[seed]
                if got != expected:
                    at = next(i for i in range(max(len(got), len(expected)))
                              if i >= len(got) or i >= len(expected) or got[i] != expected[i])
                    self.fail(
                        f"seed {seed} changed at tick {at}:\n"
                        f"  recorded: {json.dumps(expected[at] if at < len(expected) else None, ensure_ascii=False)[:1500]}\n"
                        f"  head:     {json.dumps(got[at] if at < len(got) else None, ensure_ascii=False)[:1500]}"
                    )

    def test_a_declared_difference_is_real_and_named(self) -> None:
        for seed in SEEDS:
            golden = self.goldens[seed]
            label = golden.get("expected_diff")
            if not label:
                self.assertNotIn("head_ticks", golden)
                continue
            with self.subTest(seed=seed, expected_diff=label):
                self.assertIn(label, DECLARED_DIFFS)
                self.assertNotEqual(golden["ticks"], golden["head_ticks"],
                                    "a seed marked expected_diff must still differ from c46fabe")
                held = golden.get("ci_held")
                evidence = (held["base"], held["head"]) if held else None
                self.assertEqual(
                    replay_diff.declared_difference(golden["ticks"], golden["head_ticks"], None, evidence),
                    label,
                    f"{label} has to explain every difference of the seed, tick by tick")

    def test_the_seeds_cover_every_fact_and_failure_path(self) -> None:
        inputs: set[str] = set()
        outcomes: set[str] = set()
        for seed in SEEDS:
            inputs |= generate(seed).features
            outcomes |= _outcomes(self.goldens[seed]["ticks"])
        self.assertEqual(REQUIRED_INPUTS - inputs, set())
        self.assertEqual(REQUIRED_OUTCOMES - outcomes, set())

    def test_no_seed_breaks_the_action_lock(self) -> None:
        for seed in SEEDS:
            for tick in self.traces[seed]:
                with self.subTest(seed=seed, tick=tick["tick"]):
                    self.assertNotIn("violations", tick)
                    self.assertNotIn("error", tick)


class TestTheReplayWorldNeverAsksATurnAnything(unittest.TestCase):
    """The wire under F10: the fake world only ever writes the model's own replies.

    F10 needs a prompt of the turn (`last_turn_reply` stops being `unknown`), so this
    test fails the day a scenario writes a `user` entry: that would make F10 sound in
    the replay net, and the net must keep proving no regression.
    """

    def test_the_replay_world_never_asks_a_turn_anything(self) -> None:
        for seed in range(1, 501):
            for step in generate(seed).steps:
                for op in step["ops"]:
                    if op["op"] == "entry":
                        self.assertNotIn("role", op)

        world = AoWorld()
        world.projects["p"] = WorldProject(id="p")
        world.sessions["s"] = WorldSession(
            id="s",
            project_id="p",
            role="worker",
            activity="active",
            last_activity_at="2026-12-05T10:00:00Z",
            updated_at="2026-12-05T10:00:00Z",
        )
        apply_op(
            world,
            {"op": "entry", "session": "s", "turn": "t", "at": "2026-12-05T10:01:00Z"},
        )
        self.assertEqual(world.sessions["s"].entries[0]["role"], "assistant")


class TestTheReplayWorldNeverDeclaresClosure(unittest.TestCase):
    """The wire under F11: replay entries carry `summary` only, never `text` or closure markers."""

    def test_the_replay_world_never_declares_closure(self) -> None:
        for seed in range(1, 501):
            for step in generate(seed).steps:
                for op in step["ops"]:
                    if op["op"] == "entry":
                        self.assertNotIn("text", op)
                        self.assertNotIn("CIERRE_ENCARGO:", json.dumps(op))

        world = AoWorld()
        world.projects["p"] = WorldProject(id="p")
        world.sessions["orch"] = WorldSession(
            id="orch",
            project_id="p",
            role="orchestrator",
            activity="idle",
            last_activity_at="2026-12-06T10:00:00Z",
            updated_at="2026-12-06T10:00:00Z",
        )
        apply_op(
            world,
            {"op": "entry", "session": "orch", "turn": "t", "at": "2026-12-06T10:01:00Z"},
        )
        self.assertNotIn("text", world.sessions["orch"].entries[0])


if __name__ == "__main__":
    unittest.main()
