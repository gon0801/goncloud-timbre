"""The line counter that defines the cleanup target, on synthetic input."""

from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _load_tool(name: str):
    spec = importlib.util.spec_from_file_location(f"tool_{name}", ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


medir_codigo = _load_tool("medir_codigo")

SAMPLE = '''"""Module docstring.
Second line."""
# own-line comment
x = 1  # trailing comment

def f() -> None:
    """Function docstring."""
    return None
'''


class TestMeasure(unittest.TestCase):
    def test_the_four_kinds_of_line(self) -> None:
        # Docstrings (module and function) and an own-line comment are docs; the
        # trailing comment stays code; the blank line is blank.
        self.assertEqual(medir_codigo.measure(SAMPLE), (8, 3, 4, 1))


class TestWildcardExpansion(unittest.TestCase):
    def test_a_literal_wildcard_is_expanded_when_the_shell_did_not(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "b.py").write_text("# c\n\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = medir_codigo.main([str(root / "*.py")])
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue().strip(),
                             "total 3 | código 1 | docs+comentarios 1 | en blanco 1")

    def test_a_real_path_still_works(self) -> None:
        # Bash expands the wildcard itself, so Python receives real paths.
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.py"
            path.write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(medir_codigo.expand([str(path)]), [str(path)])


if __name__ == "__main__":
    unittest.main()
