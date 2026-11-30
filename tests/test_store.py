"""The OS lock, exercised between real processes.

`OsLock` is only as good as the operating system underneath it: these tests start a
second Python process that holds the lock and then decide from this one, so a lock
that only excludes within one interpreter fails here. They also prove what the lock
buys over the old PID file: the system drops a dead holder's lock within seconds, and a reused PID
in an old `timbre.lock` cannot keep the tick out (plan §6.8, §7 PR9).

The reused-PID test deliberately imports nothing new from `timbre.store` at module
load, so it can run against the base commit and fail there with `busy` instead of an
`ImportError`.
"""

from __future__ import annotations

import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import timbre.store as store
from timbre.cli import main
from timbre.tick import run_tick

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCK_NAME = "timbre.tick.lock"

_HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    import timbre.store as store

    lock_path, ready_path = Path(sys.argv[1]), Path(sys.argv[2])
    lock = store.OsLock(lock_path)
    acquired = lock.acquire()
    ready_path.write_text("acquired" if acquired else "busy", encoding="utf-8")
    if acquired:
        time.sleep(120)
    """
)


def _start_holder(lock_path: Path, ready_path: Path) -> tuple[subprocess.Popen[bytes], str]:
    """Start a real Python process that takes `lock_path` and signals from the file."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(lock_path), str(ready_path)],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if ready_path.is_file():
            return proc, ready_path.read_text(encoding="utf-8")
        if proc.poll() is not None:
            stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            raise AssertionError(f"the lock holder exited before signalling: {stderr}")
        time.sleep(0.02)
    proc.kill()
    proc.wait(timeout=10)
    raise AssertionError("the lock holder never signalled")


def _stop(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - only a broken holder
        proc.kill()
        proc.wait(timeout=10)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:  # pragma: no cover - already closed
                pass


class TestOsLock(unittest.TestCase):
    def test_a_live_holder_blocks_another_process(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            ready = state_dir / "holder-ready.txt"
            proc, state = _start_holder(state_dir / LOCK_NAME, ready)
            try:
                self.assertEqual(state, "acquired")
                world = AoWorld()
                report = run_tick(
                    state_dir=state_dir,
                    machine="test-machine",
                    runner=world,
                    ao_bin="ao",
                )
                self.assertEqual(report.status, "busy")
                self.assertEqual(world.calls, [], "a busy tick never reads AO")

                out = io.StringIO()
                code = main(
                    ["silence", "add", "proj-x", "--state-dir", td, "--json"],
                    stdout=out,
                )
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out.getvalue())["status"], "busy")
                self.assertFalse((state_dir / "silence.json").exists())
            finally:
                _stop(proc)

    def test_the_system_drops_a_dead_holders_lock_within_seconds(self) -> None:
        """A killed holder never keeps the tick out: the OS drops its lock in seconds."""
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            ready = state_dir / "holder-ready.txt"
            proc, state = _start_holder(state_dir / LOCK_NAME, ready)
            self.assertEqual(state, "acquired")
            # Kill, never release: the OS must drop the lock with the process.
            proc.kill()
            _stop(proc)

            # Windows drops a dead process's byte-range lock a moment after the
            # process is reaped, not in the same instant; the next tick runs a
            # minute later, so a few seconds of grace keeps the property honest.
            deadline = time.monotonic() + 5.0
            while True:
                report = run_tick(
                    state_dir=state_dir,
                    machine="test-machine",
                    runner=AoWorld(),
                    ao_bin="ao",
                )
                if report.status != "busy" or time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
            self.assertEqual(report.status, "ok")

            out = io.StringIO()
            code = main(
                ["silence", "add", "proj-x", "--state-dir", td, "--json"],
                stdout=out,
            )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["action"], "added")

    def test_a_reused_pid_never_blocks_the_tick(self) -> None:
        # B5: a tick died and its PID now belongs to a live process. The old PID file
        # still names it; the OS lock knows the tick is gone.
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            (state_dir / "timbre.lock").write_text(
                f"{os.getpid()}\n", encoding="utf-8"
            )

            report = run_tick(
                state_dir=state_dir,
                machine="test-machine",
                runner=AoWorld(),
                ao_bin="ao",
            )

            self.assertEqual(report.status, "ok")

    def test_unopenable_lock_raises_instead_of_returning_busy(self) -> None:
        # Note 15: a lock that cannot be opened is a visible error, never `busy`.
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            (state_dir / LOCK_NAME).mkdir()

            with self.assertRaises(OSError):
                store.OsLock(state_dir / LOCK_NAME).acquire()

            with self.assertRaises(OSError):
                run_tick(
                    state_dir=state_dir,
                    machine="test-machine",
                    runner=AoWorld(),
                    ao_bin="ao",
                )

    def test_a_non_contention_lock_error_is_not_reported_as_busy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = store.OsLock(Path(td) / LOCK_NAME)
            target = "msvcrt.locking" if sys.platform.startswith("win") else "fcntl.flock"
            with mock.patch(target, side_effect=OSError(errno.EIO, "broken lock")):
                with self.assertRaises(OSError) as raised:
                    lock.acquire()
            self.assertEqual(raised.exception.errno, errno.EIO)
            self.assertFalse(lock.acquired)

    @unittest.skipUnless(sys.platform.startswith("win"), "msvcrt byte-range locks")
    def test_an_empty_lock_file_held_elsewhere_is_busy_not_an_error(self) -> None:
        # First Windows contender: holds byte zero of a still-empty file, exactly
        # the state after locking a fresh file. A contender that initialises the
        # file before locking would now fail on the write instead of saying busy.
        import msvcrt

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            lock_path = state_dir / LOCK_NAME
            lock_path.write_bytes(b"")

            holder = os.open(str(lock_path), os.O_RDWR)
            try:
                os.lseek(holder, 0, os.SEEK_SET)
                msvcrt.locking(holder, msvcrt.LK_NBLCK, 1)

                contender = store.OsLock(lock_path)
                self.assertFalse(contender.acquire())
                self.assertEqual(os.fstat(holder).st_size, 0)

                out = io.StringIO()
                code = main(
                    ["silence", "add", "proj-x", "--state-dir", td, "--json"],
                    stdout=out,
                )
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out.getvalue())["status"], "busy")
            finally:
                os.lseek(holder, 0, os.SEEK_SET)
                msvcrt.locking(holder, msvcrt.LK_UNLCK, 1)
                os.close(holder)
