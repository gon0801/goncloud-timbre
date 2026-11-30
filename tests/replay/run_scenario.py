"""Subprocess entry of the replay net: run scenarios against one tree, print traces.

    python -I tests/replay/run_scenario.py --tree <dir> --seeds 1,2,3
    python -I tests/replay/run_scenario.py --tree <dir> --seeds 7 --work <dir> --ticks 0:5

`--tree` is the checkout whose `timbre` package runs; the double, the generator and
the harness always come from the checkout this file lives in (the head). With `-I`
neither the current directory nor this file's directory lands on `sys.path`, so the
two trees never mix: the tree goes first, the head's `tests/` second.

Prints one JSON line per seed: {"seed", "scenario", "ticks", "wakes", "ci_held"}, where
`wakes` and `ci_held` are the per-tick evidence of the wake confirmations and of the
F2b edges kept under a silence or an escalation (outside the trace, so recorded traces
keep their bytes).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile


def _bootstrap(tree: Path) -> None:
    tests_dir = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(tree), str(tests_dir)]
    import timbre

    loaded = Path(timbre.__file__).resolve()
    if tree not in loaded.parents:
        raise SystemExit(f"timbre came from {loaded}, not from the tree {tree}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--seeds", required=True, help="comma-separated seeds")
    parser.add_argument("--include-gaps", action="store_true")
    parser.add_argument("--work", help="persistent workspace (one seed): resume a cut scenario")
    parser.add_argument("--ticks", help="start:stop, the ticks this process runs")
    parser.add_argument("--offline-at", type=int, help="force AO down on this tick")
    parser.add_argument("--export-after", action="store_true",
                        help="run `timbre state export-v1` after the last tick (PR5)")
    parser.add_argument("--state-json", action="store_true",
                        help="include the raw state.json left by the last tick")
    args = parser.parse_args(argv)

    _bootstrap(Path(args.tree).resolve())
    from replay.harness import Workspace, run_segment
    from replay.scenarios import generate

    seeds = [int(s) for s in args.seeds.split(",") if s.strip()]
    if args.work and len(seeds) != 1:
        raise SystemExit("--work takes exactly one seed")

    def read_state(workspace: Workspace) -> str:
        state_path = workspace.state_dir / "state.json"
        return state_path.read_text(encoding="utf-8") if state_path.is_file() else ""

    for seed in seeds:
        scenario = generate(seed, include_gaps=args.include_gaps)
        if args.offline_at is not None:
            scenario = scenario.with_offline_at(args.offline_at)
        start, stop = 0, len(scenario.steps)
        if args.ticks:
            raw_start, raw_stop = args.ticks.split(":")
            start = int(raw_start or 0)
            stop = int(raw_stop) if raw_stop else stop
        wakes: list[list[dict[str, object]]] = []
        ci_held: list[dict[str, str]] = []
        if args.work:
            workspace = Workspace(Path(args.work))
            ticks = run_segment(scenario, workspace, start, stop,
                                export_after=args.export_after, wakes=wakes, ci_held=ci_held)
            state_json = read_state(workspace)
        else:
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Workspace(Path(tmp))
                ticks = run_segment(scenario, workspace, start, stop,
                                    export_after=args.export_after, wakes=wakes, ci_held=ci_held)
                state_json = read_state(workspace)
        result: dict[str, object] = {
            "seed": seed,
            "scenario": scenario.sha256(),
            "ticks": ticks,
            "wakes": wakes,
            "ci_held": ci_held,
        }
        if args.state_json:
            result["state_json"] = state_json
        sys.stdout.write(json.dumps(result, sort_keys=True, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
