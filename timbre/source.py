"""The commit the running code came from, read straight out of its checkout.

Production is a separate clone that only moves at a deploy, and the scheduled task
runs with pythonw and no git on PATH, so the commit is read from `.git` itself
instead of asking git. Same-SHA restarts and branch heads in the build folder then
cannot be mistaken for what production is running.
"""

from __future__ import annotations

from pathlib import Path
import re

_SHA = re.compile(r"^[0-9a-f]{40}$")


def code_commit(code_dir: Path | None = None) -> str | None:
    """Return the full commit hash this checkout is at, or None when it has no git."""
    root = Path(__file__).resolve().parent.parent if code_dir is None else Path(code_dir)
    git_dir = _git_dir(root)
    if git_dir is None:
        return None
    head = _read(git_dir / "HEAD")
    if head is None:
        return None
    if head.startswith("ref:"):
        ref = head[len("ref:") :].strip()
        if not ref:
            return None
        sha = None
        # A linked worktree keeps its own HEAD but shares refs through commondir.
        for base in _ref_bases(git_dir):
            sha = _read(base / ref)
            if sha is not None:
                break
        if sha is None:
            sha = _packed_ref(git_dir / "packed-refs", ref)
        if sha is None:
            for base in _ref_bases(git_dir)[1:]:
                sha = _packed_ref(base / "packed-refs", ref)
                if sha is not None:
                    break
    else:
        sha = head
    if sha is None:
        return None
    sha = sha.strip().lower()
    return sha if _SHA.match(sha) else None


def _ref_bases(git_dir: Path) -> tuple[Path, ...]:
    common = _read(git_dir / "commondir")
    if common is None:
        return (git_dir,)
    target = Path(common)
    if not target.is_absolute():
        target = (git_dir / target).resolve()
    return (git_dir,) if target == git_dir.resolve() else (git_dir, target)


def _git_dir(root: Path) -> Path | None:
    dot = root / ".git"
    if dot.is_dir():
        return dot
    if dot.is_file():
        text = _read(dot)
        if text is not None and text.startswith("gitdir:"):
            target = Path(text[len("gitdir:") :].strip())
            return target if target.is_absolute() else (root / target)
    return None


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _packed_ref(path: Path, ref: str) -> str | None:
    text = _read(path)
    if text is None:
        return None
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref:
            return parts[0]
    return None
