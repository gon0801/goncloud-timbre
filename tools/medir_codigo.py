"""Count the lines of a set of Python files: real code, docs and comments, blank.

Usage: python3 tools/medir_codigo.py timbre/*.py

Bash expands the wildcard before Python sees it; PowerShell does not, so the script
expands it itself when a path still contains one.

The cleanup plan (docs/plans/2026-11-30-adelgazar/plan.md) measures its target with
the «código» number: lines that are neither blank, nor a comment, nor a docstring.
"""

from __future__ import annotations

import ast
import glob
import io
import sys
import tokenize


def measure(text: str) -> tuple[int, int, int, int]:
    """Return (total, code, docs_and_comments, blank) for one file's text."""
    lines = text.splitlines()
    docs: set[int] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docs.update(range(first.lineno, first.end_lineno + 1))
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT and lines[tok.start[0] - 1].strip().startswith("#"):
            docs.add(tok.start[0])
    blank = {i + 1 for i, line in enumerate(lines) if not line.strip()}
    docs -= blank
    return len(lines), len(lines) - len(blank) - len(docs), len(docs), len(blank)


def expand(paths: list[str]) -> list[str]:
    """Expand a wildcard the shell left literal; keep an unmatched one for the error."""
    expanded: list[str] = []
    for pattern in paths:
        expanded.extend(sorted(glob.glob(pattern)) or [pattern])
    return expanded


def main(paths: list[str]) -> int:
    total = [0, 0, 0, 0]
    for path in expand(paths):
        with open(path, encoding="utf-8") as handle:
            for i, value in enumerate(measure(handle.read())):
                total[i] += value
    print("total %d | código %d | docs+comentarios %d | en blanco %d" % tuple(total))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
