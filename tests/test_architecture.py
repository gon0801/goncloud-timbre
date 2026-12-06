"""Architecture lints: each one names the single place a fact of the code lives.

They read the source with `ast`, so a copy that sneaks back in fails here with the
file and line, whatever the tests of behaviour happen to cover.
"""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "timbre"
NOTICE_PREFIX_LITERAL = "[TIMBRE]"
# The modules that build or check a coordinator notice: none may spell the cap.
NOTICE_MODULES = ("guard.py", "decide.py", "delivery.py", "detector.py", "rules.py", "texts.py")


# The modules that build fact keys: each key comes from its function in `keys.py`.
KEY_MODULES = ("decide.py", "delivery.py", "tick.py", "detector.py", "rules.py")
KEY_PREFIXES = (
    "f1:", "f2a:", "f2b:", "f3a:", "f3b:", "f4:", "f5:", "f5o:", "f6:", "f7:", "f8:", "f9:", "f10:", "f11:",
    "qback:", "quota_enter:", "escalate_unresponsive:", "nonstd:", "cli_drift:", "unreadable:",
    "rate_cap:", "rules:", "remigrated_v1:",
)
# Keys still built in place, on purpose:
# - `rules:` keys the one-off rules-sync notice of `rules.py`, outside the detected
#   facts and their state; it has no episode the tick dedupes.
KEY_EXCEPTIONS = frozenset({("rules.py", "rules:")})


def inline_keys(root: Path = PACKAGE) -> list[str]:
    """f-strings in the key modules that start like a fact key, as `file:line:prefix`."""
    found: list[str] = []
    for name in KEY_MODULES:
        path = root / name
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.JoinedStr) or not node.values:
                continue
            head = node.values[0]
            if not (isinstance(head, ast.Constant) and isinstance(head.value, str)):
                continue
            for prefix in KEY_PREFIXES:
                if head.value.startswith(prefix) and (name, prefix) not in KEY_EXCEPTIONS:
                    found.append(f"timbre/{name}:{node.lineno}:{prefix}")
    return sorted(found, key=lambda item: (item.split(":")[0], int(item.split(":")[1])))


def _constants(path: Path) -> list[ast.Constant]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [node for node in ast.walk(tree) if isinstance(node, ast.Constant)]


def prefix_literals(root: Path = PACKAGE) -> list[str]:
    """Every string constant of the package that spells the notice prefix, as `file:line`."""
    return [
        f"{path.relative_to(root.parent).as_posix()}:{node.lineno}"
        for path in sorted(root.glob("*.py"))
        for node in _constants(path)
        if isinstance(node.value, str) and NOTICE_PREFIX_LITERAL in node.value
    ]


def kind_policy_copies(root: Path = PACKAGE) -> list[str]:
    """Per-kind policy written outside `KINDS`, as `file:line`.

    Two shapes count: a literal collection naming two or more fact kinds (what
    `_CI_NOTICE_KINDS` and the F8-covering tuple were), and a comparison against
    `"Q_quota_back"` (the streak rule copied three times).
    """
    from timbre.models import VALID_FACT_KINDS

    found: list[str] = []
    for path in sorted(root.glob("*.py")):
        if path.name == "models.py":
            continue
        where = path.relative_to(root.parent).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Tuple, ast.Set, ast.List)):
                named = [
                    e.value
                    for e in node.elts
                    if isinstance(e, ast.Constant) and e.value in VALID_FACT_KINDS
                ]
                if len(named) >= 2:
                    found.append(f"{where}:{node.lineno}")
            elif isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
                if any(isinstance(o, ast.Constant) and o.value == "Q_quota_back" for o in operands):
                    found.append(f"{where}:{node.lineno}")
    return sorted(found, key=lambda item: (item.rsplit(":", 1)[0], int(item.rsplit(":", 1)[1])))


class TestTheDetectorStaysOneFunctionPerRule(unittest.TestCase):
    MAX_FUNCTION_LINES = 80

    def test_no_detector_function_exceeds_80_lines(self) -> None:
        path = PACKAGE / "detector.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        too_long = {
            node.name: node.end_lineno - node.lineno + 1
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.end_lineno - node.lineno + 1 > self.MAX_FUNCTION_LINES
        }
        self.assertEqual(too_long, {})


class TestEveryKeyComesFromKeys(unittest.TestCase):
    def test_no_fact_key_is_built_inline(self) -> None:
        self.assertEqual(inline_keys(), [], "build the key with its function in timbre/keys.py")

    def test_the_key_lint_catches_an_inline_key_and_spares_the_exceptions(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "delivery.py").write_text(
                'a = f"quota_enter:{pid}:{turn}"\n'
                'b = f"rate_cap:{pid}:{anchor}"\n'
                'c = f"f5o:{pid}:{ts}:{n}"\n'
                'd = f"PR #{n}"\n',
                encoding="utf-8",
            )
            (pkg / "rules.py").write_text('e = f"rules:{pid}:{sid}"\n', encoding="utf-8")
            self.assertEqual(
                inline_keys(pkg),
                [
                    "timbre/delivery.py:1:quota_enter:",
                    "timbre/delivery.py:2:rate_cap:",
                    "timbre/delivery.py:3:f5o:",
                ],
            )


class TestOneSourcePerKind(unittest.TestCase):
    def test_kind_policies_live_in_kinds(self) -> None:
        self.assertEqual(kind_policy_copies(), [], "read models.KINDS instead")

    def test_the_kind_lint_catches_the_old_copies(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "delivery.py").write_text(
                'A = frozenset({"F1_worker_idle", "F2_ci_done"})\n'
                'ok = kind_label != "Q_quota_back"\n'
                'b = kind in ("F1_worker_idle", "F6_worker_hung", "F7_turn_cut")\n'
                'c = kind in ("F1_worker_idle", "quota_wait")\n',
                encoding="utf-8",
            )
            self.assertEqual(
                kind_policy_copies(pkg),
                ["timbre/delivery.py:1", "timbre/delivery.py:2", "timbre/delivery.py:3"],
            )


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


class TestOneSourcePerNoticeFact(unittest.TestCase):
    def test_notice_prefix_has_one_source(self) -> None:
        found = prefix_literals()
        self.assertEqual(len(found), 1, f"{NOTICE_PREFIX_LITERAL} spelled in: {found}")
        self.assertTrue(
            found[0].startswith("timbre/models.py:"),
            f"{NOTICE_PREFIX_LITERAL} belongs in models.NOTICE_PREFIX, found {found[0]}",
        )

    def test_notice_cap_has_one_source(self) -> None:
        from timbre import guard, models

        offenders = [
            f"timbre/{name}:{node.lineno}"
            for name in NOTICE_MODULES
            for node in _constants(PACKAGE / name)
            if type(node.value) is int and node.value == models.MAX_NOTICE_LEN
        ]
        self.assertEqual(offenders, [], "use models.MAX_NOTICE_LEN")
        self.assertIs(guard.MESSAGE_PREFIX, models.NOTICE_PREFIX)
        self.assertIs(guard.ActionGuard.MESSAGE_PREFIX, models.NOTICE_PREFIX)
        self.assertEqual(guard.MAX_MESSAGE_LEN, models.MAX_NOTICE_LEN)
        self.assertEqual(guard.ActionGuard.MAX_MESSAGE_LEN, models.MAX_NOTICE_LEN)

    def test_the_prefix_lint_catches_a_copy(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "models.py").write_text('NOTICE_PREFIX = "[TIMBRE] "\n', encoding="utf-8")
            (pkg / "other.py").write_text('x = 1\nmsg = f"[TIMBRE] {x}"\n', encoding="utf-8")
            self.assertEqual(prefix_literals(pkg), ["timbre/models.py:1", "timbre/other.py:2"])


def module_functions(path: Path) -> dict[str, int]:
    """The module-level functions of one file, with the lines each one takes."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.name: node.end_lineno - node.lineno + 1
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


RUN_TICK_MAX_LINES = 120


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


THRESHOLD_VALUES = frozenset({120, 600, 900})
# A threshold is a number that names how long a worker may stay idle, stalled, or how
# fresh a cut is; a bare timeout with another name is a different fact.
THRESHOLD_WORDS = ("idle", "stall", "cut", "hung", "fresh")
SOURCE_GLOBS = ("timbre/*.py", "tests/*.py", "tests/*/*.py", "tools/*.py")
SOURCE_MAX_LINES = 1000


def _names_a_threshold(text: str) -> bool:
    lowered = text.lower()
    return any(word in lowered for word in THRESHOLD_WORDS)


def _int_constant(node: ast.expr | None) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def threshold_copies(root: Path = PACKAGE) -> list[str]:
    """Threshold literals outside `models.DetectorConfig`, as `file:line`.

    A copy counts when a number that is one of the detector thresholds sits in an
    assignment, a parameter default or an `add_argument(default=...)` whose name
    spells idle/stall/cut/hung/fresh. `models.py` is the one source (plan §3.2, §5 #8).
    """
    found: set[str] = set()
    for path in sorted(root.glob("*.py")):
        if path.name == "models.py":
            continue
        where = path.relative_to(root.parent).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            value: int | None = None
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names, value = [node.target.id], _int_constant(node.value)
            elif isinstance(node, ast.Assign):
                names = [t.id for t in node.targets if isinstance(t, ast.Name)]
                value = _int_constant(node.value)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                positional = [*node.args.posonlyargs, *node.args.args]
                defaults = node.args.defaults
                pairs = zip(positional[-len(defaults):], defaults) if defaults else ()
                pairs = list(pairs) + list(zip(node.args.kwonlyargs, node.args.kw_defaults))
                for arg, default in pairs:
                    if _names_a_threshold(arg.arg) and _int_constant(default) in THRESHOLD_VALUES:
                        found.add(f"{where}:{node.lineno}")
            elif isinstance(node, ast.Call):
                flag = next(
                    (
                        arg.value
                        for arg in node.args
                        if isinstance(arg, ast.Constant)
                        and isinstance(arg.value, str)
                        and arg.value.startswith("--")
                    ),
                    "",
                )
                if not _names_a_threshold(flag):
                    continue
                for keyword in node.keywords:
                    if keyword.arg == "default" and _int_constant(keyword.value) in THRESHOLD_VALUES:
                        found.add(f"{where}:{node.lineno}")
            if value in THRESHOLD_VALUES and any(_names_a_threshold(name) for name in names):
                found.add(f"{where}:{node.lineno}")
    return sorted(found)


class TestThresholdsHaveOneSource(unittest.TestCase):
    def test_thresholds_have_one_source(self) -> None:
        from timbre.models import DetectorConfig

        defaults = DetectorConfig()
        self.assertEqual(
            (
                defaults.worker_idle_seconds,
                defaults.worker_stall_seconds,
                defaults.cut_turn_fresh_seconds,
            ),
            (120, 600, 900),
        )
        self.assertEqual(threshold_copies(), [], "keep 120/600/900 in models.DetectorConfig")

    def test_the_threshold_lint_catches_a_copy_outside_models(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "models.py").write_text(
                "class DetectorConfig:\n"
                "    worker_idle_seconds: int = 120\n"
                "    worker_stall_seconds: int = 600\n"
                "    cut_turn_fresh_seconds: int = 900\n",
                encoding="utf-8",
            )
            (pkg / "delivery.py").write_text(
                "IDLE_SECONDS = 120\n"
                "TIMEOUT_SECONDS = 120\n"
                "def helper(idle_seconds: int = 600):\n"
                "    return idle_seconds\n"
                "parser.add_argument(\"--stall-seconds\", default=900)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                threshold_copies(pkg),
                [
                    "timbre/delivery.py:1",
                    "timbre/delivery.py:3",
                    "timbre/delivery.py:5",
                ],
            )


def over_long_sources(root: Path = ROOT) -> list[str]:
    """Code or test files above `SOURCE_MAX_LINES`, as `path: N lines`."""
    found: list[str] = []
    for pattern in SOURCE_GLOBS:
        for path in sorted(root.glob(pattern)):
            rel = path.relative_to(root).as_posix()
            lines = len(path.read_text(encoding="utf-8").splitlines())
            if lines > SOURCE_MAX_LINES:
                found.append(f"{rel}: {lines} lines")
    return found


class TestNoCodeFileExceeds1000Lines(unittest.TestCase):
    def test_no_code_file_exceeds_1000_lines(self) -> None:
        self.assertEqual(over_long_sources(), [], "split the file; the limit is 1000 lines")

    def test_the_size_lint_catches_a_long_file(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools" / "big.py").write_text("x = 1\n" * (SOURCE_MAX_LINES + 1), encoding="utf-8")
            (root / "tools" / "small.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(over_long_sources(root), [f"tools/big.py: {SOURCE_MAX_LINES + 1} lines"])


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
