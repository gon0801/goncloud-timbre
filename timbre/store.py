"""Storage primitives: atomic writes, JSONL, the OS lock, silences and telemetry.

`events.jsonl` has always held `{"ts": ..., "event": ..., ...fields}`. `Telemetry`
is the only writer of that shape: `emit(name, **fields)` for an event this tick
builds, and `emit_all` for the ones a pure machine already returned as a mapping
(`quota.Event.to_dict`, `Baseline.advance`).

Every write of a state file goes through `atomic_write_json`/`atomic_write_text`
here; `os.replace` and `open(..., "w")` live nowhere else in `timbre/`.

The tick lock is held by the operating system on a stable file (`timbre.tick.lock`):
`flock` on Unix/macOS and `msvcrt.locking` on Windows. The OS releases it the instant
its holder dies, so there is no PID to trust and no stale lock to reclaim. A file
that cannot be opened is a visible error: a tick never runs without its lock and
never disguises that as `busy` (plan §6.8, §15 note 15).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import hashlib
import json
import ntpath
import os
from pathlib import Path
import sys
from typing import Any

from timbre.models import format_utc_timestamp

SILENCE_VERSION = 1
# What a non-blocking lock reports when another holder owns the byte: `msvcrt`
# says EACCES on Windows and `flock` says EAGAIN/EWOULDBLOCK. Anything else is a
# broken lock, not contention.
_LOCK_CONTENTION_ERRNOS = frozenset(
    {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}
)


class StateCorruptionError(RuntimeError):
    """Raised when a persisted state or silence JSON file exists but cannot be parsed safely."""

    def __init__(self, path: Path, detail: str) -> None:
        self.path = path
        self.detail = detail
        super().__init__(f"corrupt state file {path}: {detail}")


def read_json_object(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from `path`, or `None` when the file does not exist.

    A file that exists but cannot be read or parsed, or whose top level is not an
    object, raises `StateCorruptionError`: corruption is never read as an empty file.
    """
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8").lstrip("\ufeff"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StateCorruptionError(path, str(exc)) from exc
    if not isinstance(payload, Mapping):
        raise StateCorruptionError(
            path, f"expected JSON object, got {type(payload).__name__}"
        )
    return dict(payload)


def default_state_dir(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: Path | None = None,
) -> Path:
    """Return the per-user state directory (%LOCALAPPDATA%\\timbre or ~/.local/state/timbre)."""
    active_env = os.environ if env is None else env
    active_platform = sys.platform if platform is None else platform
    active_home = Path.home() if home is None else home

    if active_platform.startswith("win"):
        local_app_data = active_env.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(ntpath.join(local_app_data, "timbre"))
        return active_home / "AppData" / "Local" / "timbre"

    return active_home / ".local" / "state" / "timbre"


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    sort_keys: bool = False,
    ensure_ascii: bool = False,
) -> None:
    """Atomically write JSON to path via temporary sibling file, fsync, and os.replace.

    `sort_keys` and `ensure_ascii` keep the output of a file whose shape predates this
    helper (`repo_cache.json`) byte for byte identical to what production stored.
    """
    atomic_write_text(
        path,
        json.dumps(
            payload,
            indent=2,
            sort_keys=sort_keys,
            ensure_ascii=ensure_ascii,
        )
        + "\n",
    )


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to path via temporary sibling file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    """Append a single UTF-8 JSON line to a JSONL log file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


def file_fingerprint(path: Path, *, stat_fallback: bool = False) -> str:
    """A stable identity for a state file: its path and the hash of its bytes.

    Without `stat_fallback`, a file that cannot be read is just "unreadable". The
    tick asks for the fallback, so a file it cannot hash still gets a distinct
    identity from its modification time and size before giving up.
    """
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return f"{resolved}:sha256:{digest}"
    except OSError:
        if not stat_fallback:
            return "unreadable"
        try:
            stat = path.stat()
            return f"{resolved}:stat:{stat.st_mtime_ns}:{stat.st_size}"
        except OSError:
            return f"{resolved}:unreadable"


class OsLock:
    """A non-blocking lock the operating system holds on a stable file.

    The OS drops it the instant the holder dies, so a reused PID cannot keep the
    tick out and there is no stale lock to reclaim. The file is never unlinked: a
    lock is a byte range on an inode, not a file someone creates and deletes.

    Opening the file raises when it cannot be opened (permissions, a directory in
    its place): the tick never runs without its lock and never disguises that as
    `busy`. Only a lock another process already holds yields `acquired = False`.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.acquired = False
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Anything that fails to open is a visible error, not a silent `busy`.
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            # Take the lock first: on Windows a byte-range lock already held by
            # another handle blocks a write to that byte, so initialising the
            # file before locking would turn a contender's `busy` into an error.
            if not self._take(fd):
                os.close(fd)
                self.acquired = False
                return False
            self._keep_a_byte(fd)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        self._fd = fd
        self.acquired = True
        return True

    @staticmethod
    def _keep_a_byte(fd: int) -> None:
        # Only called while this descriptor holds byte zero, so the write cannot
        # race another contender. The lock itself already covers the empty file:
        # Windows allows locking a range beyond end-of-file.
        os.lseek(fd, 0, os.SEEK_SET)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)

    @staticmethod
    def _take(fd: int) -> bool:
        try:
            if sys.platform.startswith("win"):
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            # Only a lock another holder has is `busy`; any other error is a
            # broken lock and must be visible (plan §6.8, note 15).
            if exc.errno in _LOCK_CONTENTION_ERRNOS:
                return False
            raise
        return True

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        self.acquired = False
        if fd is None:
            return
        try:
            if sys.platform.startswith("win"):
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> OsLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


@dataclass(frozen=True, slots=True)
class StateDir:
    """The state directory and the files a tick keeps in it, named once.

    `lock()` is the one way a caller takes the tick's OS lock: `busy` when a live
    holder owns it, the same contract `OsLock` has.
    """

    path: Path

    @property
    def state(self) -> Path:
        return self.path / "state.json"

    @property
    def silence(self) -> Path:
        return self.path / "silence.json"

    @property
    def marker(self) -> Path:
        return self.path / ".state_corruption_notified.json"

    @property
    def events(self) -> Path:
        return self.path / "events.jsonl"

    @property
    def repo_cache(self) -> Path:
        return self.path / "repo_cache.json"

    @property
    def lock_file(self) -> Path:
        return self.path / "timbre.tick.lock"

    @contextmanager
    def lock(self) -> Iterator[bool]:
        """Hold the tick's lock for the block; yields whether it was taken."""
        with OsLock(self.lock_file) as held:
            yield held.acquired


class Telemetry:
    """The tick's event sink.

    A caller that measured its moment at a different point of the tick passes
    `ts=`; everyone else gets the clock the tick was built with.
    """

    def __init__(
        self,
        sink: Callable[[dict[str, Any]], None],
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._sink = sink
        self._now = now if now is not None else (lambda: datetime.now(timezone.utc))

    def now(self) -> datetime:
        """The moment this tick was built with; a caller that measured another passes `ts=`."""
        return self._now()

    def emit(self, event: str, **fields: Any) -> None:
        stamp = fields.pop("ts", None)
        if stamp is None:
            stamp = format_utc_timestamp(self._now())
        self._sink({"ts": stamp, "event": event, **fields})

    def emit_all(self, events: Iterable[Mapping[str, Any]]) -> None:
        for event in events:
            self._sink(dict(event))


@dataclass
class SilenceStore:
    version: int = SILENCE_VERSION
    entries: dict[str, dict[str, str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "entries": {pid: dict(self.entries[pid]) for pid in sorted(self.entries)},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SilenceStore:
        if not isinstance(data, Mapping):
            return cls()
        raw_entries = data.get("entries")
        entries: dict[str, dict[str, str]] = {}
        if isinstance(raw_entries, Mapping):
            for pid, val in raw_entries.items():
                if isinstance(pid, str) and isinstance(val, Mapping):
                    reason = val.get("reason")
                    since = val.get("since")
                    entries[pid] = {
                        "reason": str(reason) if reason is not None else "",
                        "since": str(since) if since is not None else "",
                    }
        return cls(version=SILENCE_VERSION, entries=entries)

    @classmethod
    def load(cls, path: Path) -> SilenceStore:
        payload = read_json_object(path)
        return cls() if payload is None else cls.from_dict(payload)

    def save(self, path: Path) -> None:
        atomic_write_json(path, self.to_dict())

    def is_silenced(self, project_id: str) -> bool:
        return project_id in self.entries

    def add(self, project_id: str, reason: str, now: datetime) -> None:
        self.entries[project_id] = {
            "reason": reason,
            "since": format_utc_timestamp(now),
        }

    def remove(self, project_id: str) -> bool:
        if project_id in self.entries:
            del self.entries[project_id]
            return True
        return False

    def list_entries(self) -> dict[str, dict[str, str]]:
        return {pid: dict(self.entries[pid]) for pid in sorted(self.entries)}
