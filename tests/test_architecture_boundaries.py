"""Architecture lints for state, the tick cycle, the outlet and the v1 removal.

They read the source with `ast`; the lints on the model, the domain and the file size
stay in `tests/test_architecture.py`.
"""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "timbre"


_PERSISTENT_MAPS = frozenset({
    "sent_keys",
    "pending_david_alerts",
    "last_alert_check",
    "unanswered_streak",
    "quota_wait",
    "ignored_failed_turns",
    "unreadable_since",
    "cuts",
})
LEDGER_MODULE = "ledger.py"
# The ledger family: `baseline.py` is the typed owner of the edge memory that used
# to live inside `Ledger`.
LEDGER_MODULES = frozenset({"ledger.py", "baseline.py"})


def persistent_map_touches(root: Path = PACKAGE) -> list[str]:
    """Every use of a persistent map outside `ledger.py`, as `file:line:name`."""
    found: list[str] = []
    for path in sorted(root.glob("*.py")):
        if path.name in LEDGER_MODULES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            name = None
            if isinstance(node, ast.Attribute) and node.attr in _PERSISTENT_MAPS:
                name = node.attr
            elif isinstance(node, ast.Name) and node.id in _PERSISTENT_MAPS:
                name = node.id
            if name is not None:
                found.append(f"timbre/{path.name}:{node.lineno}:{name}")
    return sorted(found, key=lambda item: (item.split(":")[0], int(item.split(":")[1])))


class TestOnlyTheLedgerTouchesPersistentMaps(unittest.TestCase):
    def test_only_the_ledger_touches_persistent_maps(self) -> None:
        self.assertEqual(
            persistent_map_touches(), [], "read and write state through timbre/ledger.py"
        )

    def test_the_lint_catches_a_map_outside_the_ledger(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "ledger.py").write_text('x = {"sent_keys": {}}\n', encoding="utf-8")
            (pkg / "delivery.py").write_text(
                'a = state.sent_keys["f1"]\n'
                'b = state.quota_wait.get(pid)\n'
                'c = state.unreadable_since\n'
                'ok = state.marks.delivered("f1")\n',
                encoding="utf-8",
            )
            self.assertEqual(
                persistent_map_touches(pkg),
                [
                    "timbre/delivery.py:1:sent_keys",
                    "timbre/delivery.py:2:quota_wait",
                    "timbre/delivery.py:3:unreadable_since",
                ],
            )


ONLY_PROJECTS_ATTR = "only_projects"


def only_projects_reads(root: Path = PACKAGE) -> list[str]:
    """Every read of `cfg.only_projects` in the package, as `file:line`.

    `timbre/cli.py` is spared: it hands the parsed argument to `TickConfig` and never
    decides with it. The definition in `TickConfig` is a name, not an attribute, so it
    is not a read either.
    """
    found: list[str] = []
    for path in sorted(root.glob("*.py")):
        if path.name == "cli.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == ONLY_PROJECTS_ATTR:
                found.append(f"timbre/{path.name}:{node.lineno}")
    return sorted(found, key=lambda item: (item.rsplit(":", 1)[0], int(item.rsplit(":", 1)[1])))


class TestOnlyProjectsIsReadInOnePlace(unittest.TestCase):
    def test_only_projects_is_read_in_one_place(self) -> None:
        found = only_projects_reads()
        self.assertEqual(len(found), 1, f"read in: {found}")
        self.assertTrue(
            found[0].startswith("timbre/decide.py:"),
            f"`only_projects` belongs in decide.View.of, read in {found[0]}",
        )

    def test_the_lint_catches_a_second_read(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "decide.py").write_text(
                "a = config.only_projects\nb = config.only_projects\n", encoding="utf-8"
            )
            (pkg / "delivery.py").write_text("c = config.only_projects\n", encoding="utf-8")
            (pkg / "cli.py").write_text("d = args.only_projects\n", encoding="utf-8")
            self.assertEqual(
                only_projects_reads(pkg),
                [
                    "timbre/decide.py:1",
                    "timbre/decide.py:2",
                    "timbre/delivery.py:1",
                ],
            )


QUOTA_MODULE = "quota.py"
# Methods that change a list or set in place: `wait.seen_turn_ids.extend(...)` is a
# mutation of the wait even though no attribute is assigned.
_LIST_MUTATORS = frozenset(
    {
        "append", "extend", "insert", "remove", "pop", "clear", "sort", "reverse",
        "update", "add", "discard", "setdefault", "popitem",
    }
)


def _field_written(target: ast.expr, fields: frozenset[str]) -> str | None:
    """The write into a `QuotaWait` field this assignment target performs, if any.

    Covers `wait.kind = ...`, `state.quota.waits[pid].kind = ...` and the in-place
    forms that assign through a field: `wait.seen_turn_ids[0] = ...` and
    `seen_turn_ids[0] = ...`. It keys on the field name, never on the variable name.
    """
    if isinstance(target, ast.Attribute) and target.attr in fields:
        return ast.unparse(target)
    if isinstance(target, ast.Subscript):
        base = target.value
        if isinstance(base, ast.Attribute) and base.attr in fields:
            return ast.unparse(target)
        if isinstance(base, ast.Name) and base.id in fields:
            return ast.unparse(target)
    return None


def _mutates_a_field(func: ast.Attribute, fields: frozenset[str]) -> bool:
    """`wait.seen_turn_ids.extend(...)` and `seen_turn_ids.append(...)` both mutate."""
    owner = func.value
    if isinstance(owner, ast.Attribute):
        return owner.attr in fields
    if isinstance(owner, ast.Name):
        return owner.id in fields
    return False


def _quota_wait_fields(root: Path = PACKAGE) -> frozenset[str]:
    """The declared fields of `QuotaWait`, found where the tree keeps the class.

    The class lived in `state.py` before PR6 and lives in `quota.py` from PR6 on, so
    the lint reads whichever file declares it instead of importing the type.
    """
    for name in ("quota.py", "state.py"):
        path = root / name
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "QuotaWait":
                return frozenset(
                    statement.target.id
                    for statement in node.body
                    if isinstance(statement, ast.AnnAssign)
                    and isinstance(statement.target, ast.Name)
                )
    return frozenset()


def quota_wait_mutations(root: Path = PACKAGE) -> list[str]:
    """Attribute writes of a `QuotaWait` outside `quota.py`, as `file:line:expr`."""
    fields = _quota_wait_fields(root)
    if not fields:
        return []
    found: set[tuple[str, int, str]] = set()
    for path in sorted(root.glob("*.py")):
        if path.name == QUOTA_MODULE:
            continue
        where = path.relative_to(root.parent).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                targets: list[ast.expr] = list(node.targets)
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            else:
                targets = []
            for target in targets:
                written = _field_written(target, fields)
                if written is not None:
                    found.add((where, node.lineno, written))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LIST_MUTATORS
                and _mutates_a_field(node.func, fields)
            ):
                found.add((where, node.lineno, ast.unparse(node.func)))
    return [f"{where}:{line}:{expr}" for where, line, expr in sorted(found)]


class TestQuotaWaitChangesOnlyInQuota(unittest.TestCase):
    def test_quota_wait_changes_only_in_quota(self) -> None:
        self.assertEqual(
            quota_wait_mutations(),
            [],
            "change a wait through quota.step/after_probes, never in place",
        )

    def test_the_lint_catches_a_wait_assigned_outside_quota(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "quota.py").write_text(
                "class QuotaWait:\n"
                "    kind: str\n"
                "    seen_turn_ids: list[str]\n"
                "\n"
                "wait.kind = kind\n",
                encoding="utf-8",
            )
            (pkg / "delivery.py").write_text(
                "wait.kind = kind\n"
                "wait.seen_turn_ids[0] = turn_id\n"
                "seen_turn_ids.append(turn_id)\n"
                "other.kind = kind\n"
                'book["proj"] = wait\n'
                "ok = quota.step(book, foto)\n"
                "total = len(waits)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                quota_wait_mutations(pkg),
                [
                    "timbre/delivery.py:1:wait.kind",
                    "timbre/delivery.py:2:wait.seen_turn_ids[0]",
                    "timbre/delivery.py:3:seen_turn_ids.append",
                    # The field name decides, not the variable: `other.kind` is a write
                    # into the same declared field.
                    "timbre/delivery.py:4:other.kind",
                ],
            )


def module_functions(path: Path) -> dict[str, int]:
    """The module-level functions of one file, with the lines each one takes."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.name: node.end_lineno - node.lineno + 1
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


RUN_TICK_MAX_LINES = 120


TICK_OWNERS = frozenset({"decide", "execute"})
TICK_MODULES = frozenset({"timbre.decide", "timbre.delivery"})


def direct_tick_owners(root: Path = PACKAGE) -> list[str]:
    """Every import or call of `decide`/`execute` in cli.py, as `file:line:name`.

    `cli.py` only builds a `TickEnv` and calls `TickEnv.run`; the tick sequence
    (early, Foto, outlet, prune, decide, execute, report) lives there once.
    """
    path = root / "cli.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in TICK_MODULES:
            for alias in node.names:
                if alias.name in TICK_OWNERS:
                    found.append(f"timbre/cli.py:{node.lineno}:{alias.name}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in TICK_OWNERS
        ):
            found.append(f"timbre/cli.py:{node.lineno}:{node.func.id}")
    return sorted(found, key=lambda item: int(item.split(":")[1]))



def run_tick_problems(root: Path = PACKAGE) -> list[str]:
    """Everything wrong with where `run_tick` lives and how long it is.

    At c46fabe it was one function of 933 lines in `dispatch.py`; the redesign gives
    it its own module and a screen's worth of lines, naming a method of `TickEnv` per
    step (plan §3.2, §9).
    """
    found = [
        (path.name, size)
        for path in sorted(root.glob("*.py"))
        for name, size in module_functions(path).items()
        if name == "run_tick"
    ]
    if not found:
        return ["timbre/tick.py: there is no run_tick"]
    problems: list[str] = []
    if len(found) > 1:
        problems.append(f"run_tick defined in {sorted(name for name, _ in found)}")
    module, size = found[0]
    if module != "tick.py":
        problems.append(f"run_tick lives in timbre/{module}, not timbre/tick.py")
    if size > RUN_TICK_MAX_LINES:
        problems.append(f"run_tick is {size} lines (limit {RUN_TICK_MAX_LINES})")
    return problems


class TestRunTickFitsOnAScreen(unittest.TestCase):
    """The whole tick is one short sequence of named steps (plan §3.2, §9)."""

    def test_run_tick_fits_on_a_screen(self) -> None:
        self.assertEqual(
            run_tick_problems(),
            [],
            "run_tick fits on a screen: move a step to a method of TickEnv",
        )

    def test_the_lint_catches_a_run_tick_that_grew(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            body = "\n".join(f"    x{i} = {i}" for i in range(RUN_TICK_MAX_LINES))
            (pkg / "dispatch.py").write_text(f"def run_tick():\n{body}\n", encoding="utf-8")
            self.assertEqual(
                run_tick_problems(pkg),
                [
                    "run_tick lives in timbre/dispatch.py, not timbre/tick.py",
                    f"run_tick is {RUN_TICK_MAX_LINES + 1} lines (limit {RUN_TICK_MAX_LINES})",
                ],
            )
            (pkg / "dispatch.py").unlink()
            (pkg / "tick.py").write_text("def run_tick():\n    return None\n", encoding="utf-8")
            self.assertEqual(run_tick_problems(pkg), [])


class TestOnlyTickEnvRunsATick(unittest.TestCase):
    """The tick sequence has one home: `TickEnv.run` (plan §2 PR6)."""

    def test_the_cli_never_decides_or_executes_on_its_own(self) -> None:
        self.assertEqual(
            direct_tick_owners(),
            [],
            "cli.py builds TickEnv and calls TickEnv.run; the sequence lives there",
        )

    def test_run_tick_delegates_to_the_shared_operation(self) -> None:
        path = PACKAGE / "tick.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        runs = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "run_tick"
        ]
        self.assertEqual(len(runs), 1)
        called = {
            node.func.attr
            for node in ast.walk(runs[0])
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertIn("run", called, "run_tick must return env.run()")

    def test_the_lint_catches_a_direct_decide_or_execute(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "cli.py").write_text(
                "from timbre.decide import decide\n"
                "from timbre.delivery import execute\n"
                "def go(plan):\n"
                "    plan = decide(None, None, None, None)\n"
                "    return execute(plan)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                direct_tick_owners(pkg),
                [
                    "timbre/cli.py:1:decide",
                    "timbre/cli.py:2:execute",
                    "timbre/cli.py:4:decide",
                    "timbre/cli.py:5:execute",
                ],
            )


DRY_RUN_ATTR = "dry_run"
# `timbre rules sync --dry-run` is its own rehearsal of a config write, not the tick's;
# it never reaches the outlet or the tick config. `report_text.py` only prints the
# result it is given, including its `dry_run` flag.
DRY_RUN_EXCEPTIONS = frozenset({"rules.py", "report_text.py"})


def _class_lines(tree: ast.Module, name: str) -> tuple[int, int] | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node.lineno, node.end_lineno or node.lineno
    return None


def dry_run_reads(root: Path = PACKAGE) -> list[str]:
    """Every read of a `.dry_run` attribute, as `file:line`.

    Three places may name it: `TickConfig` declares it, `cli.py` hands the parsed flag
    over, and `TickEnv` picks the outlet and the lock with it. Everyone else asks the
    outlet it was given (plan §3.2, §5 #2).
    """
    found: list[str] = []
    for path in sorted(root.glob("*.py")):
        if path.name == "cli.py" or path.name in DRY_RUN_EXCEPTIONS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        inside = _class_lines(tree, "TickEnv") if path.name == "tick.py" else None
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or node.attr != DRY_RUN_ATTR:
                continue
            if inside is not None and inside[0] <= node.lineno <= inside[1]:
                continue
            found.append(f"timbre/{path.name}:{node.lineno}")
    return sorted(found, key=lambda item: (item.rsplit(":", 1)[0], int(item.rsplit(":", 1)[1])))


class TestDryRunIsDecidedInOnePlace(unittest.TestCase):
    def test_dry_run_is_decided_in_one_place(self) -> None:
        self.assertEqual(
            dry_run_reads(),
            [],
            "read `dry_run` only in TickConfig, cli.py and TickEnv; everyone else asks the Outlet",
        )

    def test_the_lint_catches_a_second_read(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "tick.py").write_text(
                "class TickConfig:\n"
                "    dry_run: bool = False\n"
                "\n"
                "class TickEnv:\n"
                "    def outlet(self):\n"
                "        return config.dry_run\n"
                "\n"
                "def helper(config):\n"
                "    return config.dry_run\n",
                encoding="utf-8",
            )
            (pkg / "delivery.py").write_text("ok = config.dry_run\n", encoding="utf-8")
            (pkg / "cli.py").write_text("given = args.dry_run\n", encoding="utf-8")
            self.assertEqual(
                dry_run_reads(pkg),
                ["timbre/delivery.py:1", "timbre/tick.py:9"],
            )


def send_scope_literals(root: Path = PACKAGE) -> list[str]:
    """Calls that name `scope="send"` outside `ao.py`, as `file:line`.

    `AoClient.send` is the one function that runs an `ao send`, so the capability is
    declared once, in `ao.py` (plan §3.6, §15 note 11).
    """
    found: list[str] = []
    for path in sorted(root.glob("*.py")):
        if path.name == "ao.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                if (
                    keyword.arg == "scope"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value == "send"
                ):
                    found.append(f"timbre/{path.name}:{node.lineno}")
    return found


def ao_client_send_calls(root: Path = PACKAGE) -> list[str]:
    """Calls of `AoClient.send` (an argv and a timeout) outside `ao.py`, as `file:line`."""
    found: list[str] = []
    for path in sorted(root.glob("*.py")):
        if path.name == "ao.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr != "send":
                continue
            if not any(keyword.arg == "timeout" for keyword in node.keywords):
                continue
            found.append(f"timbre/{path.name}:{node.lineno}")
    return found


class TestOnlyTheOutletSends(unittest.TestCase):
    ALLOWED_SENDERS = ("outlets.py", "rules.py")

    def test_the_send_capability_is_declared_once(self) -> None:
        self.assertEqual(send_scope_literals(), [], 'the only scope="send" lives in timbre/ao.py')

    def test_only_the_outlet_and_the_rules_sync_send(self) -> None:
        offenders = [
            item for item in ao_client_send_calls() if item.split(":")[0] != "timbre/outlets.py"
            and item.split(":")[0] != "timbre/rules.py"
        ]
        self.assertEqual(offenders, [], f"only {self.ALLOWED_SENDERS} call AoClient.send")

    def test_the_lint_catches_a_send_outside_the_outlet(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "ao.py").write_text(
                "class AoClient:\n"
                "    def send(self, argv, *, timeout):\n"
                "        return run_guarded(self.runner, argv, timeout, scope=\"send\")\n",
                encoding="utf-8",
            )
            (pkg / "delivery.py").write_text(
                "res = client.send(argv, timeout=15.0)\n", encoding="utf-8"
            )
            (pkg / "detector.py").write_text(
                "res = client.send(argv, timeout=15.0)\n"
                "raw = run_guarded(None, argv, 15.0, scope=\"send\")\n",
                encoding="utf-8",
            )
            self.assertEqual(send_scope_literals(pkg), ["timbre/detector.py:2"])
            self.assertEqual(
                ao_client_send_calls(pkg),
                ["timbre/delivery.py:1", "timbre/detector.py:1"],
            )


STORE_MODULE = "store.py"


def _mode_literal(node: ast.Call) -> str | None:
    """The string mode an `open(...)` call writes with, when the mode is a literal."""
    func = node.func
    if isinstance(func, ast.Name) and func.id == "open":
        mode: ast.expr | None = node.args[1] if len(node.args) > 1 else None
    elif isinstance(func, ast.Attribute) and func.attr == "open":
        mode = node.args[0] if node.args else None
    else:
        return None
    for keyword in node.keywords:
        if keyword.arg == "mode":
            mode = keyword.value
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return mode.value
    return None


def _is_os_replace(node: ast.Call) -> bool:
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "replace"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "os"
    )


def state_write_offenders(root: Path = PACKAGE) -> list[str]:
    """`os.replace` and `open(..., "w")` outside `store.py`, as `file:line:what`.

    Every write of a state file goes through `store.atomic_write_json` or
    `store.atomic_write_text`; the temporary-file sibling and its `os.replace` live
    only there (plan §3.6, §5 #8). `autostart.py` writes the launch plist with
    `Path.write_text`, which is a config file, not Timbre state, and is not flagged.
    """
    found: list[str] = []
    for path in sorted(root.glob("*.py")):
        if path.name == STORE_MODULE:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _is_os_replace(node):
                found.append(f"timbre/{path.name}:{node.lineno}:os.replace")
            elif (mode := _mode_literal(node)) is not None and "w" in mode:
                found.append(f"timbre/{path.name}:{node.lineno}:open(w)")
    return sorted(
        found,
        key=lambda item: (item.rsplit(":", 2)[0], int(item.rsplit(":", 2)[1])),
    )


class TestStateWritesHaveOneHome(unittest.TestCase):
    def test_state_writes_live_in_store(self) -> None:
        self.assertEqual(
            state_write_offenders(),
            [],
            "write state through timbre/store.py, never with os.replace/open(..., 'w')",
        )

    def test_the_lint_catches_a_write_outside_store(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "store.py").write_text(
                "def atomic_write_text(path, text):\n"
                "    with tmp.open(\"w\", encoding=\"utf-8\") as fh:\n"
                "        fh.write(text)\n"
                "    os.replace(tmp, path)\n",
                encoding="utf-8",
            )
            (pkg / "lector.py").write_text(
                "with path.open(\"w\", encoding=\"utf-8\") as fh:\n"
                "    fh.write(text)\n"
                "os.replace(tmp, path)\n",
                encoding="utf-8",
            )
            (pkg / "autostart.py").write_text(
                "plist_path.write_text(plist_xml, encoding=\"utf-8\")\n", encoding="utf-8"
            )
            self.assertEqual(
                state_write_offenders(pkg),
                [
                    "timbre/lector.py:1:open(w)",
                    "timbre/lector.py:3:os.replace",
                ],
            )


PR_POLICY_MODULES = frozenset({"models.py", "lector.py"})


def _is_gap_scope_prs(node: ast.AST) -> bool:
    """`GapScope.PRS`, the literal that marks a project's PRs as unknown."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "PRS"
        and isinstance(node.value, ast.Name)
        and node.value.id == "GapScope"
    )


def pr_unreadable_offenders(root: Path = PACKAGE) -> list[str]:
    """Reads of `failed_gh_repos` or `GapScope.PRS` outside the one policy.

    `Foto.pr_unreadable_projects()` builds the set; `lector.py` is the only place
    that fills the field. Everyone else asks the Foto (plan §2 PR4).
    """
    found: list[str] = []
    for path in sorted(root.glob("*.py")):
        if path.name in PR_POLICY_MODULES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "failed_gh_repos":
                found.append(f"timbre/{path.name}:{node.lineno}:failed_gh_repos")
            elif _is_gap_scope_prs(node):
                found.append(f"timbre/{path.name}:{node.lineno}:GapScope.PRS")
    return sorted(
        found, key=lambda item: (item.rsplit(":", 2)[0], int(item.rsplit(":", 2)[1]))
    )


class TestPrUnreadabilityHasOneSource(unittest.TestCase):
    def test_pr_unreadability_has_one_source(self) -> None:
        self.assertEqual(
            pr_unreadable_offenders(),
            [],
            "ask Foto.pr_unreadable_projects(); never rebuild the policy",
        )

    def test_the_lint_catches_a_second_policy(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "models.py").write_text(
                "class Foto:\n"
                "    failed_gh_repos: tuple[str, ...] = ()\n"
                "    def pr_unreadable_projects(self):\n"
                "        return frozenset()\n",
                encoding="utf-8",
            )
            (pkg / "lector.py").write_text(
                "failed_gh_repos = set()\n"
                "gap = GapScope.PRS\n",
                encoding="utf-8",
            )
            (pkg / "decide.py").write_text(
                "a = foto.failed_gh_repos\n"
                "b = gap.scope is GapScope.PRS\n",
                encoding="utf-8",
            )
            (pkg / "detector.py").write_text(
                "c = foto.failed_gh_repos\n"
                "d = gap.scope is GapScope.PRS\n",
                encoding="utf-8",
            )
            self.assertEqual(
                pr_unreadable_offenders(pkg),
                [
                    "timbre/decide.py:1:failed_gh_repos",
                    "timbre/decide.py:2:GapScope.PRS",
                    "timbre/detector.py:1:failed_gh_repos",
                    "timbre/detector.py:2:GapScope.PRS",
                ],
            )


# PR11: the v1 compatibility path is gone. A `version: 1` file is a cold start,
# never a migration, and nothing in the package may name the old mirrors again.
V1_COMPAT_TOKENS = frozenset({
    "v1_compat", "migrate_v1", "export_v1", "export-v1", "notified_nonstandard",
    "covered_idle", "f1_baseline", "pending_cuts", "load_last_foto", "legacy_last_foto",
    "needs_v1_backup", "LEGACY_STATE_VERSION", "legacy_covered_idle", "legacy_nonstandard",
})


def _v1_token(node: ast.AST) -> str | None:
    """The v1 name a symbol or literal spells, if any."""
    if isinstance(node, ast.Name):
        return node.id if node.id in V1_COMPAT_TOKENS else None
    if isinstance(node, ast.Attribute):
        return node.attr if node.attr in V1_COMPAT_TOKENS else None
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name if node.name in V1_COMPAT_TOKENS else None
    if isinstance(node, ast.arg):
        return node.arg if node.arg in V1_COMPAT_TOKENS else None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value if node.value in V1_COMPAT_TOKENS else None
    return None


def v1_compat_offenders(root: Path = PACKAGE) -> list[str]:
    """Every module, import, symbol, attribute or literal of the v1 path, as `file:line:token`."""
    found: set[tuple[str, int, str]] = set()
    for path in sorted(root.glob("*.py")):
        where = path.relative_to(root.parent).as_posix()
        if path.stem in V1_COMPAT_TOKENS:
            found.add((where, 1, path.stem))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module)
                for name in names:
                    short = name.rsplit(".", 1)[-1]
                    if short in V1_COMPAT_TOKENS:
                        found.add((where, node.lineno, short))
                continue
            token = _v1_token(node)
            if token is not None:
                found.add((where, node.lineno, token))
    return [f"{where}:{line}:{token}" for where, line, token in sorted(found)]


# PR5: one AO -> Timbre frontier. Entry dates are parsed in `_entry_at` only, the
# window consumers read `TranscriptWindow`, and `lector.py` never copies the
# transcript fields one by one out of a separate return type.
TRANSCRIPT_ENTRY_DATE_OWNERS = frozenset({"_entry_at", "_parse_turn", "_unknown_turn_position"})
TRANSCRIPT_WINDOW_CONSUMERS = (
    "_parse_progress",
    "_parse_closure",
    "_turn_reply",
    "_window_covers_turn",
    "_parse_turns",
)
TRANSCRIPT_COPY_FIELDS = frozenset({
    "last_turn", "open_turn", "progress", "failed_turns", "completed_turns",
    "progress_readable", "progress_covers_turn", "last_turn_reply",
    "last_turn_asked_at", "closure",
})


def transcript_date_owners(path: Path) -> set[str]:
    """Functions that call `parse_utc_timestamp` in one module."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    owners: set[str] = set()
    for func in (
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ):
        for node in ast.walk(func):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "parse_utc_timestamp"
            ):
                owners.add(func.name)
    return owners


def transcript_copy_offenders(path: Path) -> list[str]:
    """Calls in one module that copy transcript fields by keyword, as `file:line:field`."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg in TRANSCRIPT_COPY_FIELDS:
                found.append(f"{path.name}:{node.lineno}:{keyword.arg}")
    return found


class TestTranscriptWindowHasOneFrontier(unittest.TestCase):
    def test_entry_dates_are_parsed_in_one_place(self) -> None:
        self.assertEqual(
            transcript_date_owners(PACKAGE / "transcripts.py"),
            TRANSCRIPT_ENTRY_DATE_OWNERS,
            "entries must date themselves through `_entry_at`; turns keep their own readers",
        )

    def test_every_window_consumer_reads_the_typed_window(self) -> None:
        path = PACKAGE / "transcripts.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for name in TRANSCRIPT_WINDOW_CONSUMERS:
            self.assertIn(name, functions)
            self.assertEqual(
                ast.unparse(functions[name].args.args[0].annotation),
                "TranscriptWindow",
                f"{name} must read the parsed window, not the raw payload",
            )

    def test_the_lector_no_longer_copies_transcript_fields(self) -> None:
        self.assertEqual(transcript_copy_offenders(PACKAGE / "lector.py"), [])
        for name in ("transcripts.py", "lector.py"):
            self.assertNotIn(
                "TranscriptRead", (PACKAGE / name).read_text(encoding="utf-8")
            )

    def test_the_lint_catches_a_second_frontier(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "transcripts.py").write_text(
                "def _entry_at(entry):\n"
                "    return parse_utc_timestamp(entry)\n"
                "def _parse_progress(payload):\n"
                "    return parse_utc_timestamp(payload)\n",
                encoding="utf-8",
            )
            (pkg / "lector.py").write_text(
                "replace(session, last_turn=read.last_turn)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                transcript_date_owners(pkg / "transcripts.py"),
                {"_entry_at", "_parse_progress"},
            )
            self.assertEqual(
                transcript_copy_offenders(pkg / "lector.py"),
                ["lector.py:1:last_turn"],
            )


class TestNoV1CodePathsRemain(unittest.TestCase):
    def test_no_v1_code_paths_remain(self) -> None:
        self.assertEqual(
            v1_compat_offenders(), [],
            "version 1 is a cold start: no module, import, symbol or literal of the old path",
        )

    def test_the_lint_catches_each_kind_of_v1_reference(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "v1_compat.py").write_text("x = 1\n", encoding="utf-8")
            (pkg / "ledger.py").write_text(
                "from timbre import v1_compat\n"
                "def migrate_v1(state):\n"
                "    return state.notified_nonstandard\n"
                'mode = "export-v1"\n'
                'field = "covered_idle"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                v1_compat_offenders(pkg),
                [
                    "timbre/ledger.py:1:v1_compat",
                    "timbre/ledger.py:2:migrate_v1",
                    "timbre/ledger.py:3:notified_nonstandard",
                    "timbre/ledger.py:4:export-v1",
                    "timbre/ledger.py:5:covered_idle",
                    "timbre/v1_compat.py:1:v1_compat",
                ],
            )


if __name__ == "__main__":
    unittest.main()
