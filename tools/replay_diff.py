#!/usr/bin/env python3
"""Compare Timbre's outward behaviour between a base commit and the working tree.

    python3 tools/replay_diff.py --base 3cad82d --seeds 500
    python3 tools/replay_diff.py --base 3cad82d --seeds 50 --write-golden tests/replay/golden

Which base. A refactor is compared against the commit it changes, with no declared
differences at all. For the rest of wave 1 that is `0ff120c` (main with B4 and B7);
for waves 2 and 3, the last merge of wave 1 (plan §17 note 5). `c46fabe`, which has
neither fix, is only the origin of the recorded golden traces: against it B4 shows as
a declared difference, and 7 of 500 seeds stay undeclared because B4 changes a later
prune or queue (seed 25 is one), so it is not a clean base for a refactor.

The base is checked out in a temporary `git worktree`. Every scenario runs in two
`python -I` subprocesses, one per tree, both with the head's double, generator and
harness (`tests/replay/`). Traces are compared tick by tick: `ao send` and
`--recover-only` argv, Telegram texts, silences added, dry-run announcements, the
semantic state projection and the tick status.

`--write-golden DIR` records the base traces for the seeds. A seed whose head
trace differs is written only when `declared_difference` names it (B4, textos or
both), and then the head trace goes next to it under `head_ticks`.

A difference is declared only when it is proven, never because of what the scenario
contains; the proofs themselves live in `tools/replay_proofs.py` and are re-exported
here:
- a seed with a recorded golden (`tests/replay/golden/`, same scenario, same base
  commit) that carries `expected_diff` passes only if the head trace equals its
  recorded `head_ticks`, as `tests/test_replay_golden.py` requires;
- any other seed passes only through `declared_difference`: B4, textos
  (PR-ES), B4+textos, dry_run_after_wake (PR8), B4-dry (§0.1 of the post-audit
  plan), cuota-dry (the silenced provider notice), saldo-gana (the balance that
  outranks an hour), F2b-silencio (PR-F2b) and sticky, each proven by its function
  over the two traces and, where it applies, the wake or kept-edge evidence that
  travels beside them. `--strict` turns all of them off.

Standard library only. Exit codes: 0 same, 1 differences, 2 usage.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, NamedTuple


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tests" / "replay" / "run_scenario.py"
GOLDEN_DIR = ROOT / "tests" / "replay" / "golden"
EXIT_SAME, EXIT_DIFF, EXIT_USAGE = 0, 1, 2


def _load_replay_proofs():
    """Load `replay_proofs.py` by its sibling path.

    No `tools/` on `sys.path` is needed: it works under `python3 tools/replay_diff.py`,
    under `python3 -I`, and when this file is imported with
    `importlib.util.spec_from_file_location`. The module is cached in `sys.modules`
    under a name derived from its path.
    """
    probe = Path(__file__).resolve().with_name("replay_proofs.py")
    module_name = "_timbre_replay_proofs_" + hashlib.sha1(str(probe).encode("utf-8")).hexdigest()[:16]
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(module_name, probe)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {probe}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


_proofs = _load_replay_proofs()

# Re-exported so this module keeps the public surface `tests/test_tools.py`,
# `tests/test_replay_proofs.py` and `tests/test_replay_golden.py` use, wherever the
# proof now lives.
ESCALATION_MARK = _proofs.ESCALATION_MARK
first_difference = _proofs.first_difference
b4_difference = _proofs.b4_difference
text_only_change = _proofs.text_only_change
restore_texts = _proofs.restore_texts
balance_priority = _proofs.balance_priority
declared_difference = _proofs.declared_difference
_notice_cid = _proofs._notice_cid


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


# -- running -------------------------------------------------------------------------


def run_full(tree: Path, seed: int, *, include_gaps: bool, offline_at: int | None = None,
             state_json: bool = False) -> dict[str, Any]:
    cmd = [sys.executable, "-I", str(RUNNER), "--tree", str(tree), "--seeds", str(seed)]
    if include_gaps:
        cmd.append("--include-gaps")
    if offline_at is not None:
        cmd += ["--offline-at", str(offline_at)]
    if state_json:
        cmd.append("--state-json")
    return _run(cmd)


def _run(cmd: list[str]) -> dict[str, Any]:
    res = subprocess.run(cmd, capture_output=True, text=True, cwd=tempfile.gettempdir())
    if res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[2:6])} failed:\n{res.stderr.strip()}")
    return json.loads(res.stdout.strip().splitlines()[-1])


class SeedRun(NamedTuple):
    """The two traces of one seed and, per mode, the evidence compared with them."""

    seed: int
    scenario: str
    ref: list[dict[str, Any]]
    got: list[dict[str, Any]]
    names: tuple[str, str] = ("base", "cabeza")
    ref_state: str | None = None
    got_state: str | None = None
    wakes: tuple[Any, Any] | None = None
    ci: tuple[Any, Any] | None = None


def run_state_bytes(base: Path, head: Path, seed: int, *, include_gaps: bool) -> SeedRun:
    """Both traces with the `state.json` each tree left behind."""
    ref = run_full(base, seed, include_gaps=include_gaps, state_json=True)
    got = run_full(head, seed, include_gaps=include_gaps, state_json=True)
    return SeedRun(
        seed,
        ref["scenario"],
        ref["ticks"],
        got["ticks"],
        ref_state=ref.get("state_json"),
        got_state=got.get("state_json"),
    )


def run_traces(base: Path, head: Path, seed: int, *, include_gaps: bool) -> SeedRun:
    """Both traces with the wake and CI-edge evidence the proofs read."""
    ref = run_full(base, seed, include_gaps=include_gaps)
    got = run_full(head, seed, include_gaps=include_gaps)
    return SeedRun(
        seed,
        ref["scenario"],
        ref["ticks"],
        got["ticks"],
        wakes=(ref.get("wakes"), got.get("wakes")),
        ci=(ref.get("ci_held"), got.get("ci_held")),
    )


# The fields PR4 declares dead: the base still writes them, the head must not, and
# nothing else in the file may differ.
_DEAD_QUOTA_FIELDS = ("tz_label", "error_excerpt", "david_notified_at")


def head_dead_fields(raw: str) -> list[str]:
    """The declared dead fields a state.json still writes, as readable paths."""
    payload = json.loads(raw)
    found: list[str] = []
    if "hourly_sends" in payload:
        found.append("hourly_sends")
    for pid, wait in (payload.get("quota_wait") or {}).items():
        for dead in _DEAD_QUOTA_FIELDS:
            if dead in wait:
                found.append(f"quota_wait[{pid}].{dead}")
    for pid, check in (payload.get("last_alert_check") or {}).items():
        if "orch_last_at" in check:
            found.append(f"last_alert_check[{pid}].orch_last_at")
    return found


def normalize_state_json(raw: str) -> str:
    """The base's `state.json` without the declared dead fields, re-dumped for `cmp`."""
    payload = json.loads(raw) if raw.strip() else {}
    payload.pop("hourly_sends", None)
    for wait in (payload.get("quota_wait") or {}).values():
        for dead in _DEAD_QUOTA_FIELDS:
            wait.pop(dead, None)
    for check in (payload.get("last_alert_check") or {}).values():
        check.pop("orch_last_at", None)
    return json.dumps(payload, indent=2, ensure_ascii=False)


def state_json_mismatch(ref_raw: str | None, got_raw: str | None) -> str | None:
    """Why the head's state.json is not the base's, or None when they match.

    An absent or empty file never counts as equal, and the head must already have
    dropped every declared dead field: only the base is normalized.
    """
    if not ref_raw or not got_raw or not ref_raw.strip() or not got_raw.strip():
        return "state.json ausente o vacio"
    try:
        head = json.loads(got_raw)
    except json.JSONDecodeError as exc:
        return f"state.json de la cabeza ilegible: {exc}"
    dead = head_dead_fields(got_raw)
    if dead:
        return "la cabeza escribe campos muertos: " + ", ".join(dead)
    if normalize_state_json(ref_raw) != json.dumps(head, indent=2, ensure_ascii=False):
        return "el state.json escrito no es igual al de la base"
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


def recorded_golden(seed: int, scenario: str, base_commit: str | None) -> dict[str, Any] | None:
    """The golden of this seed, when it was recorded from this scenario and this base."""
    path = GOLDEN_DIR / f"seed-{seed:03d}.json"
    if base_commit is None or not path.is_file():
        return None
    golden = json.loads(path.read_text(encoding="utf-8"))
    if golden.get("scenario") != scenario or resolve_commit(str(golden.get("base"))) != base_commit:
        return None
    return golden


def resolve_commit(rev: str) -> str | None:
    res = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
                         capture_output=True, text=True)
    return res.stdout.strip() or None if res.returncode == 0 else None


def write_golden(path: Path, seed: int, base_sha: str, scenario: str, base: list[dict[str, Any]],
                 head: list[dict[str, Any]] | None, label: str | None,
                 ci_evidence: tuple[Any, Any] | None = None) -> None:
    sys.path.insert(0, str(ROOT / "tests"))
    from replay.harness import dump_trace

    parts = [f'"seed": {seed}', f'"base": {json.dumps(base_sha)}', f'"scenario": {json.dumps(scenario)}']
    if label:
        parts.append(f'"expected_diff": {json.dumps(label)}')
    parts.append(f'"ticks": {dump_trace(base)}')
    if label and head is not None:
        parts.append(f'"head_ticks": {dump_trace(head)}')
    if label and head is not None and "F2b" in label and ci_evidence is not None:
        held_base, held_head = ci_evidence
        parts.append(f'"ci_held": {json.dumps({"base": held_base, "head": held_head}, sort_keys=True)}')
    path.write_text("{\n" + ",\n".join(parts) + "\n}\n", encoding="utf-8")


def parse_seeds(raw: str) -> list[int]:
    seeds: list[int] = []
    for part in raw.split(","):
        if "-" in part:
            low, high = part.split("-")
            seeds.extend(range(int(low), int(high) + 1))
        elif part.strip():
            seeds.append(int(part))
    return seeds


# -- main ----------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", help="commit to compare against: the commit the change starts from (0ff120c for the rest of wave 1; c46fabe only for --write-golden)")
    parser.add_argument("--base-tree", type=Path, help="use this checkout as the base instead of a worktree")
    parser.add_argument("--head", type=Path, default=ROOT,
                        help="checkout whose timbre runs as the head (default: this working tree)")
    parser.add_argument("--strict", action="store_true",
                        help="declare nothing: every difference counts, B4 included")
    parser.add_argument("--seeds", type=int, default=50, help="how many seeds (default 50)")
    parser.add_argument("--first-seed", type=int, default=1)
    parser.add_argument("--seed-list", help="explicit seeds, e.g. 1-50,114,118 (overrides --seeds)")
    parser.add_argument("--include-gaps", action="store_true", help="add the B1-B3 triggers")
    parser.add_argument("--state-bytes", action="store_true",
                        help="also require the state.json left behind to match the base byte for byte "
                             "(without the fields PR4 declares dead)")
    parser.add_argument("--write-golden", type=Path, metavar="DIR")
    parser.add_argument("--base-label", help="name stored in golden files (default: --base)")
    parser.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    args = parser.parse_args(argv)

    if (args.base is None) == (args.base_tree is None):
        parser.error("pass exactly one of --base and --base-tree")
    if args.base_tree is not None and args.base_tree.resolve() == args.head.resolve():
        parser.error("--base-tree is the head itself: the comparison would always match")
    if args.write_golden is not None and args.base is None:
        parser.error("--write-golden records from a commit: use --base")

    seeds = parse_seeds(args.seed_list) if args.seed_list else list(range(args.first_seed, args.first_seed + args.seeds))
    tmp = Path(tempfile.mkdtemp(prefix="replay-diff-"))
    trees: list[Path] = []
    try:
        if args.base_tree is not None:
            base_tree = args.base_tree.resolve()
            base_commit = None
        else:
            base_tree = add_worktree(args.base, tmp, "base")
            trees.append(base_tree)
            base_commit = resolve_commit(args.base)
        head = args.head.resolve()

        run_seed = run_state_bytes if args.state_bytes else run_traces

        def one(seed: int) -> SeedRun:
            return run_seed(base_tree, head, seed, include_gaps=args.include_gaps)

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(one, seeds))

        unexpected = 0
        for run in results:
            seed, scenario, ref, got, names = run.seed, run.scenario, run.ref, run.got, run.names
            ref_state, got_state, wakes, ci = run.ref_state, run.got_state, run.wakes, run.ci
            at = first_difference(ref, got)
            if args.state_bytes:
                mismatch = state_json_mismatch(ref_state, got_state)
                if at is not None or mismatch is not None:
                    unexpected += 1
                    where = f" en el tick {at}" if at is not None else ""
                    reason = "" if mismatch is None else f"; {mismatch}"
                    print(f"semilla {seed}: DISTINTA{where}{reason}")
                    if at is not None:
                        print(describe(ref[at] if at < len(ref) else None,
                                       got[at] if at < len(got) else None, names))
                    continue
                print(f"semilla {seed}: igual ({len(ref)} ticks, state.json igual)")
                continue
            if args.write_golden is not None:
                args.write_golden.mkdir(parents=True, exist_ok=True)
                label = declared_difference(ref, got, wakes, ci) if at is not None else None
                if at is not None and label is None:
                    unexpected += 1
                    print(f"semilla {seed}: DISTINTA en el tick {at} y ni B4 ni textos la explican entera; "
                          "no se graba")
                    print(describe(ref[at] if at < len(ref) else None, got[at] if at < len(got) else None, names))
                    continue
                write_golden(args.write_golden / f"seed-{seed:03d}.json", seed, args.base_label or args.base,
                             scenario, ref, got if at is not None else None, label, ci)
                print(f"semilla {seed}: grabada" + (f" (expected_diff: {label}, tick {at})" if label else ""))
                continue
            if at is None:
                print(f"semilla {seed}: igual ({len(ref)} ticks)")
                continue
            golden = recorded_golden(seed, scenario, base_commit) if not args.strict else None
            if golden is not None and golden.get("expected_diff"):
                if golden["ticks"] == ref and golden.get("head_ticks") == got:
                    print(f"semilla {seed}: distinta en el tick {at} (diferencia esperada: "
                          f"{golden['expected_diff']}; igual a la traza grabada, {len(got)} ticks comparados)")
                    continue
                unexpected += 1
                recorded = golden.get("head_ticks") or []
                again = first_difference(recorded, got)
                print(f"semilla {seed}: DISTINTA de su traza grabada ({golden['expected_diff']}) en el tick {again}")
                if again is not None:
                    print(describe(recorded[again] if again < len(recorded) else None,
                                   got[again] if again < len(got) else None, ("grabada", names[1])))
                continue
            label = None if args.strict else declared_difference(ref, got, wakes, ci)
            if label is not None:
                print(f"semilla {seed}: distinta desde el tick {at} (diferencia esperada: {label}; "
                      f"probada en los {len(got)} ticks)")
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
