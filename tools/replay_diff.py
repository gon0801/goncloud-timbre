#!/usr/bin/env python3
"""Compare Timbre's outward behaviour between a base commit and the working tree.

    python3 tools/replay_diff.py --base 0ff120c --seeds 500
    python3 tools/replay_diff.py --base 0ff120c --seeds 500 --cut-migration 5
    python3 tools/replay_diff.py --base 0ff120c --seeds 500 --cut-migration 5 --no-write-first
    python3 tools/replay_diff.py --base 0ff120c --seeds 500 --reverse 6 --variant emergency
    python3 tools/replay_diff.py --base c46fabe --seeds 50 --write-golden tests/replay/golden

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
  trace differs is written only when `declared_difference` names it (B4, textos or
  both), and then the head trace goes next to it under `head_ticks`.

A difference is declared only when it is proven, never because of what the scenario
contains:
- a seed with a recorded golden (`tests/replay/golden/`, same scenario, same base
  commit) that carries `expected_diff` passes only if the head trace equals its
  recorded `head_ticks`, as `tests/test_replay_golden.py` requires;- any other seed passes only through `declared_difference`:
  - B4, through `b4_difference`: in the one tick where the base escalates a project
    twice or more, the head escalates it exactly once and drops only that project's
    extra escalations and the notices left behind silenced; every other tick is
    identical. A base that already has B4 never escalates twice, so nothing is
    declared against it.
  - textos (PR-ES), through `restore_texts`: giving back the base's message to every
    send whose only change is the summary of an F2a, F2b, F3a or F3b fact leaves the
    base trace itself. Same ticks, sends, sessions, client_message_ids, keys and
    state; the rewritten summary is the one Spanish wording of the same state
    (`_SPANISH_SUMMARIES`, matched whole) with the English one's PR, sha, run id and
    seconds. A base that already speaks Spanish declares nothing.
  - B4+textos: B4 holds once the text is given back.
  - dry_run_after_wake (PR8), through `dry_run_after_wake`: the single differing tick is
    a `dry-run` tick in both traces and nothing but its announcements moves. The base's
    rehearsal did not apply the wake confirmation the tick made, so it escalated one or
    more projects; the head applies it and announces their ordinary sends instead, one
    distinct notice per escalation and no other project touched. Real ticks never
    differ, and the base's other announcements are kept, in order.
  - F2b-silencio (PR-F2b), through `f2b_silence`: every differing tick is an F2b notice
    whose edge outlived a silence or an escalation (the `F2_ci_done` row keeps its edge
    like F9's and F7's), the base never delivered that key, the notice names the same
    head and CI state its mark carries, its project was silenced after an earlier tick
    and is free when it sounds, and nothing but those notices, their marks, the streak
    they count and the fact a waiting edge is derived again moves. The F2b edges each
    run kept travel as evidence (`held_f2b` in `tests/replay/harness.py`); without it
    nothing is declared. `F2b-silencio+textos` when PR-ES's text is the other half.
  `--strict` turns all of them off.

Standard library only. Exit codes: 0 same, 1 differences, 2 usage, 3 needs a later PR.
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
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


def _mentions(text: str, project: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(project)}(?![\w-])", text) is not None


def _escalations(tick: dict[str, Any]) -> Counter[str]:
    found: Counter[str] = Counter()
    for text in tick.get("telegrams", []):
        if ESCALATION_MARK in text and "proyecto " in text:
            found[text.split("proyecto ", 1)[1].split(".", 1)[0]] += 1
    return found


def _key_project(key: str) -> str | None:
    parts = key.split(":")
    return parts[1] if len(parts) > 1 else None


def b4_difference(base: list[dict[str, Any]], head: list[dict[str, Any]]) -> bool:
    """True only when B4 (one escalation per project and tick) explains every difference.

    Exactly one tick differs. In it the base escalates some projects twice or more and
    the head escalates each of them exactly once. The head's Telegrams are the base's
    minus, for each of those projects, everything after its first escalation (the
    extra escalations and the notices B4 leaves waiting as silenced). The head's state
    is the base's minus marks and queued alerts of those projects. Nothing else moves:
    sends, recovers, silences, status, fact count and every other tick are identical.
    """
    at = first_difference(base, head)
    if at is None or len(base) != len(head):
        return False
    if any(base[i] != head[i] for i in range(len(base)) if i != at):
        return False
    b, h = base[at], head[at]
    doubled = {project for project, count in _escalations(b).items() if count >= 2}
    if not doubled or any(_escalations(h)[project] != 1 for project in doubled):
        return False
    if any(b.get(field) != h.get(field) for field in (set(b) | set(h)) - {"telegrams", "state"}):
        return False
    expected: list[str] = []
    escalated: set[str] = set()
    for text in b.get("telegrams", []):
        owner = next((project for project in sorted(doubled) if _mentions(text, project)), None)
        if owner is None:
            expected.append(text)
        elif owner not in escalated:
            expected.append(text)
            if ESCALATION_MARK in text:
                escalated.add(owner)
    if h.get("telegrams", []) != expected:
        return False
    bs, hs = b.get("state", {}), h.get("state", {})
    if any(bs.get(field) != hs.get(field) for field in (set(bs) | set(hs)) - {"sent+", "queue"}):
        return False
    base_marks, head_marks = bs.get("sent+", {}), hs.get("sent+", {})
    if any(base_marks.get(key) != value for key, value in head_marks.items()):
        return False
    if any(_key_project(key) not in doubled for key in set(base_marks) - set(head_marks)):
        return False
    base_queue, head_queue = bs.get("queue", []), hs.get("queue", [])
    dropped = [key for key in base_queue if key not in head_queue]
    if head_queue != [key for key in base_queue if key not in dropped]:
        return False
    return all(_key_project(key) in doubled for key in dropped)


# PR-ES: the four summaries as the base wrote them, and the one Spanish wording the
# head may use for each state. A head summary must match its pattern whole, and every
# group must give back the base's data: the same PR (in the sentence and in the merge
# command), the same short sha (and a merge head that starts with it), the same run
# and seconds. The base never named the reviewed worker, so `worker` only has to be
# someone other than the coordinator the notice goes to.
_ENGLISH_SUMMARIES: dict[str, re.Pattern[str]] = {
    "F2_pr_approved": re.compile(r"PR #(?P<pr>\d+) approved on (?P<sha>\S{1,8}) with CI (?P<state>passing|none)"),
    "F2_ci_done": re.compile(r"PR #(?P<pr>\d+) CI pending -> (?P<state>passing|failing) on (?P<sha>\S{1,8})"),
    "F3_review_cancelled": re.compile(r"PR #(?P<pr>\d+) review (?P<run>\S+) (?P<state>cancelled|failed)"),
    "F3_review_stalled": re.compile(
        r"PR #(?P<pr>\d+) review (?P<run>\S+) (?P<state>running|pending) for (?P<secs>\d+)s"),
}
_RERUN = r"Lanza otra con ao review trigger (?P<worker>\S+) --rerun o con otro revisor\."
_SPANISH_SUMMARIES: dict[str, dict[str, re.Pattern[str]]] = {
    "F2_pr_approved": {
        "passing": re.compile(r"PR #(?P<pr>\d+) aprobado sobre (?P<sha>\S+) con CI en verde\. Intégralo con "
                              r"gh pr merge (?P<merge_pr>\d+) --merge --match-head-commit (?P<head>\S+)\."),
        "none": re.compile(r"PR #(?P<pr>\d+) aprobado sobre (?P<sha>\S+) y no tiene CI\. Pega en el PR "
                           r"la salida real de las pruebas e intégralo con gh pr merge (?P<merge_pr>\d+) "
                           r"--merge --match-head-commit (?P<head>\S+)\."),
    },
    "F2_ci_done": {
        "passing": re.compile(r"PR #(?P<pr>\d+) en (?P<sha>\S+): CI terminó con éxito"),
        "failing": re.compile(r"PR #(?P<pr>\d+) en (?P<sha>\S+): CI terminó con fallo"),
    },
    "F3_review_cancelled": {
        "cancelled": re.compile(r"La revisión (?P<run>\S+) del PR #(?P<pr>\d+) se canceló\. " + _RERUN),
        "failed": re.compile(r"La revisión (?P<run>\S+) del PR #(?P<pr>\d+) falló\. " + _RERUN),
    },
    "F3_review_stalled": {
        "running": re.compile(r"La revisión (?P<run>\S+) del PR #(?P<pr>\d+) lleva (?P<secs>\d+)s "
                              r"en curso sin veredicto\. " + _RERUN),
        "pending": re.compile(r"La revisión (?P<run>\S+) del PR #(?P<pr>\d+) lleva (?P<secs>\d+)s "
                              r"pendiente sin veredicto\. " + _RERUN),
    },
}
_NOTICE = re.compile(r"\[TIMBRE\] (?P<label>[A-Za-z0-9_+]+) \((?P<pid>[^()]*)\): (?P<body>.*)", re.DOTALL)


def _segments(label: str, body: str) -> list[tuple[str, str]] | None:
    """A notice's facts as (kind, summary), the way `_notice_text` joined them."""
    kinds = label.split("+")
    if len(kinds) == 1:
        return [(label, body)]
    starts = list(re.finditer(rf"(?:^|; )({'|'.join(map(re.escape, kinds))}): ", body))
    if not starts or starts[0].start() != 0:
        return None
    return [(m.group(1), body[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(body)])
            for i, m in enumerate(starts)]


def _same_facts_in_spanish(kind: str, base: str, head: str, destination: str) -> bool:
    """The head's summary is the one Spanish wording of the base's English one, with its data."""
    english = _ENGLISH_SUMMARIES.get(kind)
    found = english.fullmatch(base) if english is not None else None
    if found is None:
        return False
    data = found.groupdict()
    state = data.pop("state")
    spanish = _SPANISH_SUMMARIES[kind][state].fullmatch(head)
    if spanish is None:
        return False
    said = spanish.groupdict()
    if any(said.get(name) != value for name, value in data.items()):
        return False
    if "merge_pr" in said and said["merge_pr"] != data["pr"]:
        return False
    if "head" in said and said["head"][:8] != data["sha"]:
        return False
    return "worker" not in said or said["worker"] != destination


def text_only_change(base: str, head: str, destination: str) -> bool:
    """True only when a notice changed nothing but the text of its F2a, F2b, F3a and F3b facts.

    Same kinds and project in the prefix, same facts in the same order; every other
    fact's summary byte for byte; each changed summary was the base's English one and
    the head's is the Spanish wording of the same state with the same data
    (`_SPANISH_SUMMARIES`). `destination` is the session the notice goes to.
    """
    b, h = _NOTICE.fullmatch(base), _NOTICE.fullmatch(head)
    if b is None or h is None or (b["label"], b["pid"]) != (h["label"], h["pid"]) or base == head:
        return False
    left, right = _segments(b["label"], b["body"]), _segments(h["label"], h["body"])
    if left is None or right is None or [k for k, _ in left] != [k for k, _ in right]:
        return False
    for (kind, old), (_, new) in zip(left, right):
        if old != new and not _same_facts_in_spanish(kind, old, new, destination):
            return False
    return True


def restore_texts(base: list[dict[str, Any]], head: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The head with each send that changed only by PR-ES text given back the base's text.

    A send is touched only when it is the same send of the same tick: same position,
    session and client_message_id. Everything else is left as the head had it, so
    whatever else differs still shows.
    """
    restored = json.loads(json.dumps(head))
    for b, h in zip(base, restored):
        for where in (lambda tick: tick, lambda tick: tick.get("dry", {})):
            old, new = where(b).get("sends"), where(h).get("sends")
            if not isinstance(old, list) or not isinstance(new, list) or len(old) != len(new):
                continue
            for i, (was, now) in enumerate(zip(old, new)):
                if (len(was) == len(now) == 3 and was[:2] == now[:2]
                        and isinstance(was[2], str) and isinstance(now[2], str)
                        and text_only_change(was[2], now[2], now[0])):
                    new[i] = [*now[:2], was[2]]
    return restored


REHEARSAL_NOTICE = re.compile(r"^\[TIMBRE\] [^()\s]+ \(([^()]*)\): ", re.DOTALL)


def _escalated_projects(tick: dict[str, Any]) -> list[str]:
    dry = tick.get("dry") or {}
    escalations = dry.get("escalations") or []
    return [project for project in escalations if isinstance(project, str)]


def _projects_of_sends(sends: Any) -> list[str] | None:
    """The project each dry send names in its notice head, or None if one is unreadable."""
    if not isinstance(sends, list):
        return None
    found: list[str] = []
    for send in sends:
        if not isinstance(send, list) or len(send) != 3 or not isinstance(send[2], str):
            return None
        match = REHEARSAL_NOTICE.match(send[2])
        if match is None:
            return None
        found.append(match.group(1))
    return found


def dry_run_after_wake(
    base: list[dict[str, Any]],
    head: list[dict[str, Any]],
    wake_evidence: tuple[list[Any], list[Any]] | None = None,
) -> bool:
    """True only when the one difference is a rehearsal showing the send the tick makes.

    Against a base without the PR8 delivery, a dry-run tick that confirms a wake in the
    same tick escalates a project whose streak the rehearsal had not reset; the head
    applies the confirmation, so it announces the ordinary send instead. What is proven
    here is exactly that: one tick differs, it is a `dry-run` tick in both traces, every
    other field of it — its real sends, recovers, Telegrams, silences, status, facts,
    violations and state — is identical, the base escalated one or more projects and the
    head escalates none, the base's own announcements are kept in order, and the head's
    extra announcements are distinct and counted one per escalation, each naming the
    project it replaces and going to the coordinator that tick woke.

    `wake_evidence` is `(base_wakes, head_wakes)`, one list per tick (see
    `tests/replay/harness.py`): without it nothing is declared, so a claim that cannot
    show the confirmed wake is never made. The trace itself keeps no wake confirmation,
    which is why the evidence travels beside it.
    """
    at = first_difference(base, head)
    if at is None or len(base) != len(head):
        return False
    if any(base[i] != head[i] for i in range(len(base)) if i != at):
        return False
    b, h = base[at], head[at]
    if not b.get("dry_run") or not h.get("dry_run"):
        return False
    if any(b.get(field) != h.get(field) for field in (set(b) | set(h)) - {"dry"}):
        return False
    b_dry, h_dry = b.get("dry") or {}, h.get("dry") or {}
    if any(b_dry.get(field) != h_dry.get(field) for field in (set(b_dry) | set(h_dry))
           if field not in ("sends", "escalations")):
        return False
    escalated = _escalated_projects(b)
    if not escalated or _escalated_projects(h):
        return False
    old = b_dry.get("sends") or []
    new = h_dry.get("sends") or []
    if not isinstance(old, list) or not isinstance(new, list) or new[: len(old)] != old:
        return False
    extras = new[len(old):]
    projects = _projects_of_sends(extras)
    if projects is None or not projects:
        return False
    if len({tuple(send) for send in extras}) != len(extras):
        return False  # a duplicated announcement is not a replacement
    if Counter(projects) != Counter(escalated):
        return False
    if wake_evidence is None:
        return False
    base_wakes, head_wakes = wake_evidence
    if not isinstance(base_wakes, list) or not isinstance(head_wakes, list):
        return False
    if len(base_wakes) != len(base) or len(head_wakes) != len(head):
        return False
    if base_wakes[at] != head_wakes[at]:
        return False
    woken = {
        wake.get("project_id"): wake.get("orch_id")
        for wake in head_wakes[at]
        if isinstance(wake, dict)
    }
    for send, project in zip(extras, projects):
        if not isinstance(send[0], str) or woken.get(project) != send[0]:
            return False  # the replacement must go to the coordinator that was woken
    return all(project in woken for project in escalated)


# PR-F2b (§11 #5): the F2b edge survives a silence and an escalation, like F9's and
# F7's. One key: `keys.f2b`, and one notice: the solo `F2_ci_done` summary PR-ES
# writes in Spanish.
_F2B_KEY = re.compile(r"^f2b:(?P<pid>[^:]+):pr(?P<pr>\d+):(?P<head>[^:]+):(?P<state>passing|failing)$")


def _notice_cid(key: str) -> str:
    """`keys.client_message_id`: the id `ao send` receives for a notice key."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _solo_f2b_notice(message: Any) -> tuple[str, int, str, str] | None:
    """(project, PR, head as printed, CI state) when the notice is one F2_ci_done fact."""
    if not isinstance(message, str):
        return None
    notice = _NOTICE.fullmatch(message)
    if notice is None or notice["label"] != "F2_ci_done":
        return None
    for state, pattern in _SPANISH_SUMMARIES["F2_ci_done"].items():
        found = pattern.fullmatch(notice["body"])
        if found is not None:
            return notice["pid"], int(found["pr"]), found["sha"], state
    return None


def _delivered_keys(trace: list[dict[str, Any]]) -> set[str]:
    """Every fact key the trace shows delivered, or delivered and later pruned."""
    keys: set[str] = set()
    for tick in trace:
        state = tick.get("state") or {}
        keys.update(state.get("sent+") or {})
        keys.update(state.get("sent-") or [])
    return keys


def _silenced_after(tick: dict[str, Any]) -> set[str]:
    """The projects silenced when the tick ended: the trace keeps the whole map."""
    return set((tick.get("state") or {}).get("silence") or {})


def _notice_projects(trace: list[dict[str, Any]]) -> list[set[str]] | None:
    """The project each tick sent a counted coordinator notice to, per tick.

    The streak of a project grows once per tick in which it received a notice, never
    more, so this is what an extra F2b notice may move. A notice made only of quota
    probes is exempt; a send this cannot read is never guessed.
    """
    per_tick: list[set[str]] = []
    for tick in trace:
        found: set[str] = set()
        for send in tick.get("sends") or []:
            if not isinstance(send, list) or len(send) != 3 or not isinstance(send[2], str):
                return None
            notice = _NOTICE.fullmatch(send[2])
            if notice is None:
                return None
            if notice["label"].split("+") != ["Q_quota_back"]:
                found.add(notice["pid"])
        per_tick.append(found)
    return per_tick


def _added_sends(old: Any, new: Any) -> list[Any] | None:
    """The sends the head added, keeping the base's in order; None when one was lost."""
    old_sends = old if isinstance(old, list) else []
    new_sends = new if isinstance(new, list) else []
    added: list[Any] = []
    index = 0
    for send in new_sends:
        if index < len(old_sends) and send == old_sends[index]:
            index += 1
        else:
            added.append(send)
    if index != len(old_sends):
        return None
    return added


def f2b_silence(
    base: list[dict[str, Any]],
    head: list[dict[str, Any]],
    evidence: tuple[list[Any], list[Any]] | None = None,
) -> bool:
    """True only when every difference is an F2b edge that outlived a silence.

    PR-F2b (§11 #5): the `F2_ci_done` row keeps its edge under every hold and deferral,
    exactly like F9's and F7's, so a CI that finished while the project was silenced —
    or in the tick that escalated it — is still news once the silence is gone. That,
    and nothing else, is what this proves, tick by tick:

    - a differing tick moves only `sends`, `state.sent+`, `state.streak` and `hechos`.
      No send is lost, and no Telegram, recover, silence, violation, status, queued
      alert or provider wait changes;
    - every send the head gained carries exactly one `F2_ci_done` fact, and the mark it
      leaves agrees with it: `f2b:<project>:pr<N>:<head>:<state>` delivered under the
      client_message_id of the send, with the head the notice prints a prefix of the
      one stored, so it is the same head and the same CI state the CI finished on;
    - the base never delivered that key in any tick, so the base is the one that lost
      the edge;
    - the notice's project was silenced after an earlier tick and is not silenced after
      the tick the notice sounds in. That silence — a `silence add`, or the one an
      escalation leaves behind — is the hold that ate the edge in the base;
    - the exact key was held in **both** runs on an earlier tick, before it sounded or
      before it only waited: the base derived that completion and held it (then lost
      it), the head derived the same one. A key neither run ever held is not this
      difference, and neither is a fact only the head derived while a project waits;
    - while the edge waits, the head derives the fact again each tick, so a silenced
      tick counts one fact more per kept key, the same way an F9 or F7 edge waits; the
      streak of a project carries the notices it received and nothing else.

    `evidence` is `(base_held, head_held)`, one list per tick with the F2b keys each run
    kept under a silence or an escalation (`replay.harness.held_f2b`). Without it
    nothing is declared: the fact a silenced tick counted is not in the trace, which
    keeps no telemetry.
    """
    if evidence is None or base == head or len(base) != len(head):
        return False
    base_held, head_held = evidence
    if not isinstance(base_held, list) or not isinstance(head_held, list):
        return False
    if len(base_held) != len(base) or len(head_held) != len(head):
        return False
    delivered = _delivered_keys(base)
    base_notices, head_notices = _notice_projects(base), _notice_projects(head)
    if base_notices is None or head_notices is None:
        return False
    sounds: set[str] = set()
    offset: Counter[str] = Counter()
    base_offset: Counter[str] = Counter()
    for index, (b, h) in enumerate(zip(base, head)):
        for project in base_notices[index]:
            base_offset[project] += 1
        for project in head_notices[index]:
            offset[project] += 1
        if b == h:
            continue
        if any(b.get(field) != h.get(field) for field in (set(b) | set(h))
               if field not in ("hechos", "sends", "state")):
            return False
        before, after = b.get("state") or {}, h.get("state") or {}
        if any(before.get(field) != after.get(field) for field in (set(before) | set(after))
               if field not in ("sent+", "streak")):
            return False
        added = _added_sends(b.get("sends"), h.get("sends"))
        if added is None:
            return False
        base_marks = before.get("sent+") or {}
        head_marks = after.get("sent+") or {}
        if base_marks.keys() - head_marks.keys():
            return False  # a delivery mark the base wrote and the head lost
        marks = {key: value for key, value in head_marks.items()
                 if base_marks.get(key) != value}
        keys_now: list[str] = []
        for send in added:
            if not isinstance(send, list) or len(send) != 3:
                return False
            _session, cid, message = send
            fact = _solo_f2b_notice(message)
            if fact is None:
                return False
            project, number, printed, state = fact
            found = [
                key for key, mark in marks.items()
                if (parsed := _F2B_KEY.fullmatch(key)) is not None
                and (parsed["pid"], int(parsed["pr"]), parsed["state"]) == (project, number, state)
                and parsed["head"].startswith(printed)
                and mark == ["sent", cid] and cid == _notice_cid(key)
            ]
            if len(found) != 1:
                return False
            key = found[0]
            if key in delivered or key in sounds or index == 0:
                return False
            silenced_before = any(project in _silenced_after(tick) for tick in head[:index])
            if not silenced_before or project in _silenced_after(h):
                return False
            # The key itself was derived and held by both runs before it sounded.
            if not _held_before(base_held, head_held, key, index):
                return False
            sounds.add(key)
            keys_now.append(key)
        if set(marks) != set(keys_now):
            return False
        held_head = set(head_held[index] or {})
        held_base = set(base_held[index] or {})
        if held_base - held_head:
            return False  # a kept edge the base held must still be kept
        newly_held = held_head - held_base
        for key in sorted(newly_held):
            parsed = _F2B_KEY.fullmatch(key)
            if parsed is None or key in delivered:
                return False
            if parsed["pid"] not in _silenced_after(h):
                return False
            # An edge that only waits (no notice yet) is evidence both runs held it on
            # an earlier tick: a fact only the head derived is no deferred completion.
            if not _held_before(base_held, head_held, key, index):
                return False
        counted = newly_held | set(keys_now)
        if (h.get("hechos") or 0) - (b.get("hechos") or 0) != len(counted):
            return False
        old = before.get("streak") or {}
        new = after.get("streak") or {}
        for project in set(old) | set(new):
            if (new.get(project, 0) - old.get(project, 0)) != offset[project] - base_offset[project]:
                return False
    return bool(sounds or _newly_held_keys(base_held, head_held))


def _held_before(base_held: list[Any], head_held: list[Any], key: str, index: int) -> bool:
    """True when both runs held this exact key on a tick before `index`."""
    return any(key in (base_held[i] or {}) and key in (head_held[i] or {}) for i in range(index))


def _newly_held_keys(base_held: list[Any], head_held: list[Any]) -> set[str]:
    """The F2b keys the head kept that the base did not, over the whole run."""
    return {
        key
        for index, held in enumerate(head_held)
        for key in (held or {})
        if key not in (base_held[index] or {})
    }


def declared_difference(
    base: list[dict[str, Any]],
    head: list[dict[str, Any]],
    wake_evidence: tuple[list[Any], list[Any]] | None = None,
    ci_evidence: tuple[list[Any], list[Any]] | None = None,
) -> str | None:
    """Name what explains every difference between two traces, or None.

    `textos` when giving back the base's text to the sends PR-ES rewrote leaves the
    base itself; `B4` when `b4_difference` holds; `B4+textos` when B4 holds once the
    text is given back; `dry_run_after_wake` when the one differing tick is a rehearsal
    that now announces the send the tick makes instead of the escalation the base's
    rehearsal showed, with the confirmed wake of that tick as evidence (plan §3.3);
    `F2b-silencio` when every difference is an F2b notice whose edge outlived a
    silence or an escalation, with the F2b edges each run kept as evidence (§11 #5).
    """
    if base == head:
        return None
    restored = restore_texts(base, head)
    texts = restored != head
    if texts and restored == base:
        return "textos"
    if b4_difference(base, restored):
        return "B4+textos" if texts else "B4"
    if dry_run_after_wake(base, restored, wake_evidence):
        return "dry_run_after_wake"
    if f2b_silence(base, restored, ci_evidence):
        return "F2b-silencio+textos" if texts else "F2b-silencio"
    return None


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

    if (args.base is None) == (args.base_tree is None):
        parser.error("pass exactly one of --base and --base-tree")
    if args.base_tree is not None and args.base_tree.resolve() == args.head.resolve():
        parser.error("--base-tree is the head itself: the comparison would always match")
    if args.write_golden is not None and args.base is None:
        parser.error("--write-golden records from a commit: use --base")
    if args.cut_migration is not None and args.reverse is not None:
        parser.error("--cut-migration and --reverse are separate runs")
    if args.state_bytes and (args.cut_migration is not None or args.reverse is not None):
        parser.error("--state-bytes compares two whole runs: it goes without --cut-migration or --reverse")
    if args.no_write_first and args.cut_migration is None:
        parser.error("--no-write-first goes with --cut-migration")
    if args.reverse is not None and args.variant in ("c", "d") and not args.pr4:
        print(f"--reverse variante {args.variant}: requiere PR4. Pasa --pr4 <sha del merge del PR4>; "
              "hasta que exista, esta variante no corre.")
        return EXIT_NEEDS_LATER_PR
    if args.reverse is not None and args.variant in ("a", "b", "c") and not has_export_v1(args.head.resolve()):
        print(f"--reverse variante {args.variant}: requiere PR5 (`timbre state export-v1`), que esta "
              "cabeza no tiene. No se simula: la variante queda lista para cuando exista.")
        return EXIT_NEEDS_LATER_PR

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
        pr4_tree = None
        if args.pr4:
            pr4_tree = add_worktree(args.pr4, tmp, "pr4")
            trees.append(pr4_tree)
        head = args.head.resolve()
        full_run = args.cut_migration is None and args.reverse is None

        def one(seed: int) -> tuple[int, str, list[dict[str, Any]], list[dict[str, Any]],
                                     tuple[str, str], str | None, str | None,
                                     tuple[list[Any], list[Any]] | None,
                                     tuple[list[Any], list[Any]] | None]:
            if args.state_bytes:
                ref = run_full(base_tree, seed, include_gaps=args.include_gaps, state_json=True)
                got = run_full(head, seed, include_gaps=args.include_gaps, state_json=True)
                return (seed, ref["scenario"], ref["ticks"], got["ticks"], ("base", "cabeza"),
                        ref.get("state_json"), got.get("state_json"), None, None)
            if args.cut_migration is not None:
                k = args.cut_migration
                offline = k if args.no_write_first else None
                ref = run_full(base_tree, seed, include_gaps=args.include_gaps, offline_at=offline)
                n = len(ref["ticks"])
                got = run_chain([(base_tree, 0, k, False), (head, k, n, False)], seed,
                                include_gaps=args.include_gaps, offline_at=offline)
                return (seed, ref["scenario"], ref["ticks"], got, ("base", f"base<{k}+cabeza"),
                        None, None, None, None)
            if args.reverse is not None:
                k = args.reverse
                if args.variant == "d":
                    ref = run_full(head, seed, include_gaps=args.include_gaps)
                    n = len(ref["ticks"])
                    mid = k + max(1, (n - k) // 2)
                    got = run_chain([(head, 0, k, False), (pr4_tree, k, mid, False), (head, mid, n, False)],
                                    seed, include_gaps=args.include_gaps)
                    return (seed, ref["scenario"], ref["ticks"], got, ("cabeza", "cabeza>PR4>cabeza"),
                            None, None, None, None)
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
                return (seed, ref["scenario"], ref["ticks"], got,
                        ("base", f"cabeza<{k}+{args.variant}"), None, None, None, None)
            ref = run_full(base_tree, seed, include_gaps=args.include_gaps)
            got = run_full(head, seed, include_gaps=args.include_gaps)
            return (seed, ref["scenario"], ref["ticks"], got["ticks"], ("base", "cabeza"),
                    None, None, (ref.get("wakes"), got.get("wakes")),
                    (ref.get("ci_held"), got.get("ci_held")))

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(one, seeds))

        unexpected = 0
        for seed, scenario, ref, got, names, ref_state, got_state, wakes, ci in results:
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
            golden = recorded_golden(seed, scenario, base_commit) if full_run and not args.strict else None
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
