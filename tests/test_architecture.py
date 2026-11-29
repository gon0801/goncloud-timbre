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
NOTICE_MODULES = ("guard.py", "dispatch.py", "detector.py", "rules.py")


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


class TestOneSourcePerKind(unittest.TestCase):
    def test_kind_policies_live_in_kinds(self) -> None:
        self.assertEqual(kind_policy_copies(), [], "read models.KINDS instead")

    def test_the_kind_lint_catches_the_old_copies(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "dispatch.py").write_text(
                'A = frozenset({"F1_worker_idle", "F2_ci_done"})\n'
                'ok = kind_label != "Q_quota_back"\n'
                'b = kind in ("F1_worker_idle", "F6_worker_hung", "F7_turn_cut")\n'
                'c = kind in ("F1_worker_idle", "quota_wait")\n',
                encoding="utf-8",
            )
            self.assertEqual(
                kind_policy_copies(pkg),
                ["timbre/dispatch.py:1", "timbre/dispatch.py:2", "timbre/dispatch.py:3"],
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
        from timbre import dispatch, guard, models

        offenders = [
            f"timbre/{name}:{node.lineno}"
            for name in NOTICE_MODULES
            for node in _constants(PACKAGE / name)
            if type(node.value) is int and node.value == models.MAX_NOTICE_LEN
        ]
        self.assertEqual(offenders, [], "use models.MAX_NOTICE_LEN")
        self.assertIs(guard.MESSAGE_PREFIX, models.NOTICE_PREFIX)
        self.assertIs(dispatch.ActionGuard.MESSAGE_PREFIX, models.NOTICE_PREFIX)
        self.assertEqual(guard.MAX_MESSAGE_LEN, models.MAX_NOTICE_LEN)
        self.assertEqual(dispatch.ActionGuard.MAX_MESSAGE_LEN, models.MAX_NOTICE_LEN)

    def test_the_prefix_lint_catches_a_copy(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "models.py").write_text('NOTICE_PREFIX = "[TIMBRE] "\n', encoding="utf-8")
            (pkg / "other.py").write_text('x = 1\nmsg = f"[TIMBRE] {x}"\n', encoding="utf-8")
            self.assertEqual(prefix_literals(pkg), ["timbre/models.py:1", "timbre/other.py:2"])


if __name__ == "__main__":
    unittest.main()
