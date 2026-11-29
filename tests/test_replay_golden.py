"""The replay net inside the suite: 50 fixed seeds against traces recorded from c46fabe.

Each golden file under `tests/replay/golden/` holds the trace that `c46fabe` (the base
of wave 1) produced for one seed, recorded with

    python3 tools/replay_diff.py --base c46fabe --base-label c46fabe --seeds 50 \
        --write-golden tests/replay/golden

This test regenerates each scenario, runs it in-process through `run_tick` and
compares the trace byte for byte. A seed whose behaviour changed on purpose after
c46fabe carries `expected_diff` (B4: one escalation per project and tick; B7: a full
`gh` page is unread) and pins the reviewed head trace under `head_ticks`; the base
trace stays next to it so the difference can be read in review. There is no mask.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from replay.harness import dump_trace, run_scenario  # noqa: E402
from replay.scenarios import generate  # noqa: E402

GOLDEN_DIR = TESTS_DIR / "replay" / "golden"
SEEDS = range(1, 51)
DECLARED_DIFFS = {"B4", "B7"}
RECORD_HINT = (
    "python3 tools/replay_diff.py --base c46fabe --base-label c46fabe --seeds 50 "
    "--write-golden tests/replay/golden"
)

# What the 50 seeds must exercise between them, so the net cannot thin out silently.
REQUIRED_INPUTS = {
    "cut", "cut_while_busy", "balance", "quota_with_time", "quota_unknown", "send_fail", "send_lost",
    "telegram_fail", "silence_add", "silence_rm", "only_project", "dry_run",
    "jump_over_7_days", "daemon_offline", "gh_fail", "gh_flood", "orch_terminated",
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


if __name__ == "__main__":
    unittest.main()
