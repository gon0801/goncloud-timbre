"""Behavior tests for reading the commit the running code came from."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from timbre.source import code_commit

SHA_MAIN = "478d22abf7d45025cf82bb745ea48f9c9c6de73c"
SHA_OTHER = "0123456789abcdef0123456789abcdef01234567"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestCodeCommit(unittest.TestCase):
    def test_a_plain_checkout_reports_the_branch_head(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root / ".git" / "HEAD", "ref: refs/heads/main\n")
            _write(root / ".git" / "refs" / "heads" / "main", SHA_MAIN + "\n")
            self.assertEqual(code_commit(root), SHA_MAIN)

    def test_the_production_folder_is_read_while_the_build_folder_moves(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prod = Path(td) / "produccion"
            build = Path(td) / "construccion"
            _write(prod / ".git" / "HEAD", "ref: refs/heads/main\n")
            _write(prod / ".git" / "refs" / "heads" / "main", SHA_MAIN + "\n")
            _write(build / ".git" / "HEAD", "ref: refs/heads/plano-15-saldo-y-carpeta\n")
            _write(build / ".git" / "refs" / "heads" / "plano-15-saldo-y-carpeta", SHA_OTHER + "\n")

            self.assertEqual(code_commit(prod), SHA_MAIN)
            self.assertEqual(code_commit(build), SHA_OTHER)

    def test_a_packed_ref_still_reports_the_head(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root / ".git" / "HEAD", "ref: refs/heads/main\n")
            _write(
                root / ".git" / "packed-refs",
                "# pack-refs with: peeled fully-peeled sorted\n"
                f"{SHA_MAIN} refs/heads/main\n",
            )
            self.assertEqual(code_commit(root), SHA_MAIN)

    def test_a_linked_worktree_reports_the_commit_its_gitdir_holds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "wt"
            gitdir = Path(td) / "repo" / ".git" / "worktrees" / "wt"
            _write(root / ".git", f"gitdir: {gitdir.as_posix()}\n")
            _write(gitdir / "HEAD", SHA_OTHER + "\n")
            self.assertEqual(code_commit(root), SHA_OTHER)

    def test_a_folder_without_git_or_with_garbage_reports_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertIsNone(code_commit(root))
            _write(root / ".git" / "HEAD", "ref: refs/heads/main\n")
            _write(root / ".git" / "refs" / "heads" / "main", "not-a-sha\n")
            self.assertIsNone(code_commit(root))


if __name__ == "__main__":
    unittest.main()
