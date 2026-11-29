"""Structure checks of the redesign, in report mode until the PR that enforces them.

- `test_agents_md_cites_only_existing_symbols`: every test, file and symbol the
  "Rules and what enforces them" table of AGENTS.md cites has to exist. Today it
  only warns; the PR4 turns `AGENTS_MD_ENFORCED` on (plan §7, note 17).
- File size limits: no code or test file above `MAX_LINES`, except those listed in
  `SIZE_EXCEPTIONS` with the size they had when the list was written. Disabled
  (`SIZE_LIMITS_ENFORCED = False`); each PR that shrinks a file lowers or drops its
  entry, and the PR10 turns the limit on.

Both checkers are tested against a synthetic input, so switching them on later
switches on something that is known to catch what it claims.
"""

from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
import unittest
import warnings

ROOT = Path(__file__).resolve().parents[1]
AGENTS_MD_ENFORCED = False
SIZE_LIMITS_ENFORCED = False
MAX_LINES = 1000
# Files above MAX_LINES when the list was written (2026-11-29), with their size then.
SIZE_EXCEPTIONS: dict[str, int] = {
    "timbre/dispatch.py": 2444,
    "timbre/lector.py": 1365,
    "tests/test_timbre.py": 7983,
    "tests/test_lector.py": 3178,
    "tests/test_detector.py": 1971,
}
SIZE_GLOBS = ("timbre/*.py", "tests/*.py", "tests/*/*.py", "tools/*.py")

_CELL_TOKEN = re.compile(r"`([^`]+)`")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _rules_table_cells(md_text: str) -> list[str]:
    """The "Enforced by" cell of every row of the rules table."""
    cells: list[str] = []
    in_table = False
    for line in md_text.splitlines():
        if line.startswith("## "):
            in_table = line.strip() == "## Rules and what enforces them"
            continue
        if in_table and line.startswith("|") and not line.startswith("| ---"):
            parts = [part.strip() for part in line.strip().strip("|").split("|")]
            if len(parts) >= 2 and parts[-1] != "Enforced by":
                cells.append(parts[-1])
    return cells


def _test_index(root: Path) -> tuple[dict[str, set[str]], set[str]]:
    """Classes of the test files with their methods, and every test name anywhere."""
    classes: dict[str, set[str]] = {}
    names: set[str] = set()
    for path in sorted((root / "tests").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                methods = {n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
                classes.setdefault(node.name, set()).update(methods)
                classes.setdefault(f"{path.relative_to(root).as_posix()}::{node.name}", set()).update(methods)
                names.add(node.name)
                names.update(methods)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
    return classes, names


def missing_citations(md_text: str, root: Path = ROOT) -> list[str]:
    """Citations of the rules table that point at nothing in `root`."""
    classes, test_names = _test_index(root)
    sources = [*sorted((root / "timbre").glob("*.py")), *sorted((root / "tools").glob("*.py")),
               *sorted((root / "tests").rglob("*.py"))]
    code = "\n".join(p.read_text(encoding="utf-8") for p in sources)
    missing: list[str] = []
    for cell in _rules_table_cells(md_text):
        for token in _CELL_TOKEN.findall(cell):
            token = token.strip()
            if " " in token or "=" in token or len(token) < 4:
                continue  # a command, an argument or a short label, not a citation
            if "::" in token:
                parts = token.lstrip("._").split("::")
                if parts[0].endswith(".py"):
                    if not (root / parts[0]).is_file():
                        missing.append(token)
                    elif len(parts) >= 2 and f"{parts[0]}::{parts[1]}" not in classes:
                        missing.append(token)
                    elif len(parts) == 3 and parts[2] not in classes.get(f"{parts[0]}::{parts[1]}", set()):
                        missing.append(token)
                elif parts[0] not in classes or (len(parts) > 1 and parts[1] not in classes[parts[0]]):
                    missing.append(token)
            elif token.endswith((".py", ".md", "/")):
                if not (root / token).exists():
                    missing.append(token)
            elif token.lstrip("._").startswith(("test_", "Test")):
                if token.lstrip("._") not in test_names:
                    missing.append(token)
            else:
                for ident in _IDENT.findall(token):
                    if len(ident) >= 4 and not re.search(rf"\b{re.escape(ident)}\b", code):
                        missing.append(token)
                        break
    return missing


def oversized_files(root: Path = ROOT) -> list[str]:
    """Files above MAX_LINES that are not excepted, or that grew past their exception."""
    found: list[str] = []
    for pattern in SIZE_GLOBS:
        for path in sorted(root.glob(pattern)):
            rel = path.relative_to(root).as_posix()
            lines = len(path.read_text(encoding="utf-8").splitlines())
            allowed = SIZE_EXCEPTIONS.get(rel, MAX_LINES)
            if lines > allowed:
                found.append(f"{rel}: {lines} lines (limit {allowed})")
    return found


class TestAgentsMdCitations(unittest.TestCase):
    def test_agents_md_cites_only_existing_symbols(self) -> None:
        missing = missing_citations((ROOT / "AGENTS.md").read_text(encoding="utf-8"))
        if AGENTS_MD_ENFORCED:
            self.assertEqual(missing, [])
        elif missing:
            message = "AGENTS.md cites what does not exist (report mode until PR4): " + ", ".join(missing)
            warnings.warn(message, stacklevel=1)
            sys.stderr.write(message + "\n")

    def test_the_checker_flags_what_does_not_exist(self) -> None:
        ghost = "no_such_" + "function_anywhere"  # built, so this file does not define the word
        table = "\n".join([
            "## Rules and what enforces them",
            "| Rule | Enforced by |",
            "| --- | --- |",
            "| one | `fact_client_message_id` in `timbre/dispatch.py`; `tests/test_guard.py` |",
            f"| two | `{ghost}` in `timbre/nowhere.py`; "
            "`tests/test_timbre.py::TestNoSuchClass`, `TestDispatchFlows::test_no_such_test`, "
            "`test_no_such_test_either`, `rules/worker.md`, `mode=ro`, `ao send` |",
        ])
        self.assertEqual(
            missing_citations(table),
            [ghost, "timbre/nowhere.py", "tests/test_timbre.py::TestNoSuchClass",
             "TestDispatchFlows::test_no_such_test", "test_no_such_test_either"],
        )


class TestFileSizes(unittest.TestCase):
    def test_no_file_grows_past_its_limit(self) -> None:
        found = oversized_files()
        if SIZE_LIMITS_ENFORCED:
            self.assertEqual(found, [])
        elif found:
            warnings.warn("files over their size limit (disabled until PR10): " + ", ".join(found), stacklevel=1)

    def test_the_size_checker_flags_a_file_over_its_limit(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools" / "big.py").write_text("x = 1\n" * (MAX_LINES + 1), encoding="utf-8")
            (root / "tools" / "small.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(oversized_files(root), [f"tools/big.py: {MAX_LINES + 1} lines (limit {MAX_LINES})"])


if __name__ == "__main__":
    unittest.main()
