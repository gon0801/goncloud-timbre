#!/usr/bin/env python3
"""Compare Timbre's outward behaviour between a base commit and the working tree.

    python3 tools/replay_diff.py --base c46fabe --seeds 50
    python3 tools/replay_diff.py --base c46fabe --seeds 50 --cut-migration 5
    python3 tools/replay_diff.py --base c46fabe --seeds 50 --cut-migration 5 --no-write-first
    python3 tools/replay_diff.py --base c46fabe --seeds 50 --reverse 6 --variant emergency
    python3 tools/replay_diff.py --base c46fabe --seeds 50 --write-golden tests/replay/golden

The base is checked out in a temporary `git worktree`. Every scenario runs in two
`python -I` subprocesses, one per tree, both with the head's double, generator and
harness (`tests/replay/`). Traces are compared tick by tick: `ao send` and
`--recover-only` argv, Telegram texts, silences added, dry-run announcements, the
semantic state projection and the tick status.

Modes:
- default: base and head run the whole scenario; the traces must match.
- `--cut-migration K`: the base runs ticks [0, K) and the head the rest on the same
  state dir; the result must match the base alone (a migration neither resends nor
  loses). `--no-write-first` makes the head's first tick end without saving (AO
  down on tick K, in the reference too), the case of §4.3.
- `--reverse K --variant V`: the head runs K ticks and an older tree takes over on
  the same state dir (§4.4). `emergency` (checkout without export) runs today. `a`,
  `b` and `c` need `timbre state export-v1` (PR5); `c` and `d` need the PR4 merge
  (`--pr4 <sha>`). Without them the tool says so and exits 3: it never pretends.
- `--write-golden DIR`: record the base traces for the seeds. A seed whose head
  trace differs is written only when the difference is one of the declared ones
  (B4: two escalations of one project in a tick; B7: a full `gh` page), and then
  the reviewed head trace goes next to it under `head_ticks`.

Standard library only. Exit codes: 0 same, 1 differences, 2 usage, 3 needs a later PR.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tests" / "replay" / "run_scenario.py"
GOLDEN_DIR = ROOT / "tests" / "replay" / "golden"
EXIT_SAME, EXIT_DIFF, EXIT_USAGE, EXIT_NEEDS_LATER_PR = 0, 1, 2, 3
ESCALATION_MARK = "El coordinador no respondió"


# -- trees ---------------------------------------------------------------------------


def add_worktree(sha: str, parent: Path, name: str) -> Path:
    path = parent / name
    subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", "--quiet", str(path), sha],
                   check=True, capture_output=True, text=True)
    return path


def remove_worktree(path: Path) -> None:
    subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(path)],
                   capture_output=True, text=True)
    subprocess.run(["git", "-C", str(ROOT), "worktree", "prune"], capture_output=True, text=True)


def has_export_v1(tree: Path) -> bool:
    """True once the tree's CLI has `timbre state export-v1` (PR5)."""
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]); from timbre.cli import main\n"
        "try:\n    main(['state', 'export-v1', '--help'])\nexcept SystemExit as e:\n"
        "    sys.exit(0 if e.code in (0, None) else 1)\nsys.exit(1)"
    )
    res = subprocess.run([sys.executable, "-I", "-c", probe, str(tree)], capture_output=True, text=True)
    return res.returncode == 0


# -- running -------------------------------------------------------------------------


def run_full(tree: Path, seed: int, *, include_gaps: bool, offline_at: int | None = None) -> dict[str, Any]:
    cmd = [sys.executable, "-I", str(RUNNER), "--tree", str(tree), "--seeds", str(seed)]
    if include_gaps:
        cmd.append("--include-gaps")
    if offline_at is not None:
        cmd += ["--offline-at", str(offline_at)]
    return _run(cmd)


def run_chain(segments: list[tuple[Path, int, int, bool]], seed: int, *, include_gaps: bool,
              offline_at: int | None = None) -> list[dict[str, Any]]:
    """Run consecutive tick ranges, each in its tree, on one shared workspace."""
    ticks: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="replay-chain-") as work:
        for tree, start, stop, export_after in segments:
            cmd = [sys.executable, "-I", str(RUNNER), "--tree", str(tree), "--seeds", str(seed),
                   "--work", work, "--ticks", f"{start}:{stop}"]
            if include_gaps:
                cmd.append("--include-gaps")
            if offline_at is not None:
                cmd += ["--offline-at", str(offline_at)]
            if export_after:
                cmd.append("--export-after")
            ticks.extend(_run(cmd)["ticks"])
    return ticks


def _run(cmd: list[str]) -> dict[str, Any]:
    res = subprocess.run(cmd, capture_output=True, text=True, cwd=tempfile.gettempdir())
    if res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[2:6])} failed:\n{res.stderr.strip()}")
    return json.loads(res.stdout.strip().splitlines()[-1])


# -- comparing -----------------------------------------------------------------------


def first_difference(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> int | None:
    for index in range(max(len(left), len(right))):
        a = left[index] if index < len(left) else None
        b = right[index] if index < len(right) else None
        if a != b:
            return index
    return None


def describe(left: dict[str, Any] | None, right: dict[str, Any] | None, names: tuple[str, str]) -> str:
    if left is None or right is None:
        return f"    una traza termina antes ({names[0]}: {left is not None}, {names[1]}: {right is not None})"
    lines = []
    for field in sorted(set(left) | set(right)):
        if left.get(field) != right.get(field):
            lines.append(f"    {field}:\n      {names[0]}: {json.dumps(left.get(field), ensure_ascii=False)[:600]}"
                         f"\n      {names[1]}: {json.dumps(right.get(field), ensure_ascii=False)[:600]}")
    return "\n".join(lines)


def declared_difference(base: list[dict[str, Any]], seed: int, diff_at: int, include_gaps: bool) -> str | None:
    """Name the declared change behind a difference, or None when it is not one."""
    sys.path.insert(0, str(ROOT / "tests"))
    from replay.scenarios import generate

    scenario = generate(seed, include_gaps=include_gaps)
    # The first differing tick carries the cause; later ticks only inherit it.
    tick = base[diff_at] if diff_at < len(base) else {}
    texts = [t for t in tick.get("telegrams", []) if ESCALATION_MARK in t]
    projects = [t.split("proyecto ", 1)[1].split(".", 1)[0] for t in texts if "proyecto " in t]
    if len(projects) != len(set(projects)):
        return "B4"
    if any(op["op"] == "gh_flood" for step in scenario.steps[: diff_at + 1] for op in step["ops"]):
        return "B7"
    return None


def golden_labels() -> dict[int, str]:
    labels: dict[int, str] = {}
    for path in sorted(GOLDEN_DIR.glob("seed-*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("expected_diff"):
            labels[int(data["seed"])] = data["expected_diff"]
    return labels


def write_golden(path: Path, seed: int, base_sha: str, scenario: str, base: list[dict[str, Any]],
                 head: list[dict[str, Any]] | None, label: str | None) -> None:
    sys.path.insert(0, str(ROOT / "tests"))
    from replay.harness import dump_trace

    parts = [f'"seed": {seed}', f'"base": {json.dumps(base_sha)}', f'"scenario": {json.dumps(scenario)}']
    if label:
        parts.append(f'"expected_diff": {json.dumps(label)}')
    parts.append(f'"ticks": {dump_trace(base)}')
    if label and head is not None:
        parts.append(f'"head_ticks": {dump_trace(head)}')
    path.write_text("{\n" + ",\n".join(parts) + "\n}\n", encoding="utf-8")


# -- main ----------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", required=True, help="commit to compare against (c46fabe for wave 1)")
    parser.add_argument("--seeds", type=int, default=50, help="how many seeds (default 50)")
    parser.add_argument("--first-seed", type=int, default=1)
    parser.add_argument("--include-gaps", action="store_true", help="add the B1-B3 triggers")
    parser.add_argument("--cut-migration", type=int, metavar="K")
    parser.add_argument("--no-write-first", action="store_true",
                        help="with --cut-migration: the head's first tick saves nothing")
    parser.add_argument("--reverse", type=int, metavar="K")
    parser.add_argument("--variant", choices=["a", "b", "c", "d", "emergency"], default="emergency")
    parser.add_argument("--pr4", help="merge commit of PR4, for --reverse variants c and d")
    parser.add_argument("--write-golden", type=Path, metavar="DIR")
    parser.add_argument("--base-label", help="name stored in golden files (default: --base)")
    parser.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    args = parser.parse_args(argv)

    if args.cut_migration is not None and args.reverse is not None:
        parser.error("--cut-migration and --reverse are separate runs")
    if args.no_write_first and args.cut_migration is None:
        parser.error("--no-write-first goes with --cut-migration")
    if args.reverse is not None and args.variant in ("c", "d") and not args.pr4:
        print(f"--reverse variante {args.variant}: requiere PR4. Pasa --pr4 <sha del merge del PR4>; "
              "hasta que exista, esta variante no corre.")
        return EXIT_NEEDS_LATER_PR
    if args.reverse is not None and args.variant in ("a", "b", "c") and not has_export_v1(ROOT):
        print(f"--reverse variante {args.variant}: requiere PR5 (`timbre state export-v1`), que esta "
              "cabeza no tiene. No se simula: la variante queda lista para cuando exista.")
        return EXIT_NEEDS_LATER_PR

    seeds = list(range(args.first_seed, args.first_seed + args.seeds))
    expected = golden_labels()
    tmp = Path(tempfile.mkdtemp(prefix="replay-diff-"))
    trees: list[Path] = []
    try:
        base_tree = add_worktree(args.base, tmp, "base")
        trees.append(base_tree)
        pr4_tree = None
        if args.pr4:
            pr4_tree = add_worktree(args.pr4, tmp, "pr4")
            trees.append(pr4_tree)
        head = ROOT

        def one(seed: int) -> tuple[int, str, list[dict[str, Any]], list[dict[str, Any]], tuple[str, str]]:
            if args.cut_migration is not None:
                k = args.cut_migration
                offline = k if args.no_write_first else None
                ref = run_full(base_tree, seed, include_gaps=args.include_gaps, offline_at=offline)
                n = len(ref["ticks"])
                got = run_chain([(base_tree, 0, k, False), (head, k, n, False)], seed,
                                include_gaps=args.include_gaps, offline_at=offline)
                return seed, ref["scenario"], ref["ticks"], got, ("base", f"base<{k}+cabeza")
            if args.reverse is not None:
                k = args.reverse
                if args.variant == "d":
                    ref = run_full(head, seed, include_gaps=args.include_gaps)
                    n = len(ref["ticks"])
                    mid = k + max(1, (n - k) // 2)
                    got = run_chain([(head, 0, k, False), (pr4_tree, k, mid, False), (head, mid, n, False)],
                                    seed, include_gaps=args.include_gaps)
                    return seed, ref["scenario"], ref["ticks"], got, ("cabeza", "cabeza>PR4>cabeza")
                ref = run_full(base_tree, seed, include_gaps=args.include_gaps)
                n = len(ref["ticks"])
                older = pr4_tree if args.variant == "c" else base_tree
                if args.variant == "emergency":
                    segments = [(head, 0, k, False), (older, k, n, False)]
                elif args.variant == "b":
                    segments = [(head, 0, k, True), (head, k, k + 1, False), (older, k + 1, n, False)]
                else:
                    segments = [(head, 0, k, True), (older, k, n, False)]
                got = run_chain(segments, seed, include_gaps=args.include_gaps)
                return seed, ref["scenario"], ref["ticks"], got, ("base", f"cabeza<{k}+{args.variant}")
            ref = run_full(base_tree, seed, include_gaps=args.include_gaps)
            got = run_full(head, seed, include_gaps=args.include_gaps)
            return seed, ref["scenario"], ref["ticks"], got["ticks"], ("base", "cabeza")

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(one, seeds))

        unexpected = 0
        for seed, scenario, ref, got, names in results:
            at = first_difference(ref, got)
            label = None if at is None else declared_difference(ref, seed, at, args.include_gaps)
            if args.write_golden is not None:
                args.write_golden.mkdir(parents=True, exist_ok=True)
                if at is not None and label is None:
                    unexpected += 1
                    print(f"semilla {seed}: DISTINTA en el tick {at} y no es una diferencia declarada; no se graba")
                    print(describe(ref[at] if at < len(ref) else None, got[at] if at < len(got) else None, names))
                    continue
                write_golden(args.write_golden / f"seed-{seed:03d}.json", seed, args.base_label or args.base,
                             scenario, ref, got if at is not None else None, label)
                print(f"semilla {seed}: grabada" + (f" (expected_diff: {label}, tick {at})" if label else ""))
                continue
            if at is None:
                print(f"semilla {seed}: igual ({len(ref)} ticks)")
                continue
            full_run = args.cut_migration is None and args.reverse is None
            known = label or (expected.get(seed) if full_run else None)
            if known:
                print(f"semilla {seed}: distinta en el tick {at} (diferencia esperada: {known})")
                continue
            unexpected += 1
            print(f"semilla {seed}: DISTINTA en el tick {at}")
            print(describe(ref[at] if at < len(ref) else None, got[at] if at < len(got) else None, names))
        print(f"{len(seeds)} semillas, {unexpected} con diferencias no declaradas")
        return EXIT_DIFF if unexpected else EXIT_SAME
    finally:
        for tree in reversed(trees):
            remove_worktree(tree)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
