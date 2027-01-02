"""Architecture lints: each one names the single place a fact of the code lives.

They read the source with `ast`, so a copy that sneaks back in fails here with the
file and line, whatever the tests of behaviour happen to cover. The lints on state,
the tick cycle, the outlet and the removal of v1 live in
`tests/test_architecture_boundaries.py`.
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
# `texts.py` picks the wording of a kind; it reads the row, it does not decide it.
KIND_POLICY_EXEMPT = frozenset({"texts.py"})


# The modules that build fact keys: each key comes from its function in `keys.py`.
KEY_MODULES = ("decide.py", "delivery.py", "tick.py", "detector.py", "rules.py")
KEY_PREFIXES = (
    "f1:", "f2a:", "f2b:", "f3a:", "f3b:", "f4:", "f5:", "f5o:", "f6:", "f7:", "f8:", "f9:", "f10:", "f11:", "f12:",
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
    `_CI_NOTICE_KINDS` and the F8-covering tuple were), and a comparison against any
    fact kind (the streak, quota, F8 and F9 rules copied in place). `texts.py` is
    exempt: it renders a kind, it does not decide it.
    """
    from timbre.models import VALID_FACT_KINDS

    found: list[str] = []
    for path in sorted(root.glob("*.py")):
        if path.name == "models.py" or path.name in KIND_POLICY_EXEMPT:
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
                if any(
                    isinstance(o, ast.Constant) and o.value in VALID_FACT_KINDS
                    for o in operands
                ):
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

    def test_the_kind_lint_catches_a_kind_comparison_and_spares_texts(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "decide.py").write_text(
                'if hecho.kind == "F8_worker_report":\n'
                '    pass\n'
                'if "F9_worker_new" != hecho.kind:\n'
                '    pass\n',
                encoding="utf-8",
            )
            (pkg / "texts.py").write_text(
                'if hecho.kind == "F4_orch_terminated":\n'
                '    pass\n',
                encoding="utf-8",
            )
            self.assertEqual(
                kind_policy_copies(pkg),
                ["timbre/decide.py:1", "timbre/decide.py:3"],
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
        # The cap and the prefix are read from `models`, never copied beside them.
        self.assertFalse(hasattr(guard, "MESSAGE_PREFIX"))
        self.assertFalse(hasattr(guard, "MAX_MESSAGE_LEN"))
        self.assertFalse(hasattr(guard.ActionGuard, "MESSAGE_PREFIX"))
        self.assertFalse(hasattr(guard.ActionGuard, "MAX_MESSAGE_LEN"))

    def test_the_prefix_lint_catches_a_copy(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "models.py").write_text('NOTICE_PREFIX = "[TIMBRE] "\n', encoding="utf-8")
            (pkg / "other.py").write_text('x = 1\nmsg = f"[TIMBRE] {x}"\n', encoding="utf-8")
            self.assertEqual(prefix_literals(pkg), ["timbre/models.py:1", "timbre/other.py:2"])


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


if __name__ == "__main__":
    unittest.main()
