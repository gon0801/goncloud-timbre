"""Persistent state, atomic JSON writes, JSONL audit log, silence store, and PID lock."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
import json
import ntpath
import os
from pathlib import Path
import sys
import time
from typing import Any
import uuid

from timbre.models import Foto, format_utc_timestamp, parse_utc_timestamp
from timbre.quota import ProviderStopKind

SILENCE_VERSION = 1
DEFAULT_LOCK_STALE_SECONDS = 300.0


class StateCorruptionError(RuntimeError):
    """Raised when a persisted state or silence JSON file exists but cannot be parsed safely."""

    def __init__(self, path: Path, detail: str) -> None:
        self.path = path
        self.detail = detail
        super().__init__(f"corrupt state file {path}: {detail}")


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


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write JSON to path via temporary sibling file, fsync, and os.replace."""
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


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


def _default_is_pid_alive(pid: int) -> bool | None:
    """Return True if pid is alive, False if dead, or None if indeterminate."""
    if pid <= 0:
        return False

    if sys.platform.startswith("win"):
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            process_query_limited_info = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited_info, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == still_active
                return None
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _try_acquire_os_lock(path: Path) -> int | None:
    """Acquire a non-blocking OS-held exclusive lock on a stable file (never unlinked)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        return None
    try:
        if sys.platform.startswith("win"):
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _release_os_lock(fd: int) -> None:
    """Release and close an OS-held lock descriptor without unlinking the underlying file."""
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


class PidLock:
    """Non-blocking single-instance PID lock file with dead/stale lock recovery."""

    def __init__(
        self,
        path: Path,
        *,
        stale_seconds: float = DEFAULT_LOCK_STALE_SECONDS,
        reclaim_stale_seconds: float = 10.0,
        is_pid_alive: Callable[[int], bool | None] | None = None,
    ) -> None:
        self.path = path
        self.stale_seconds = stale_seconds
        self.reclaim_stale_seconds = reclaim_stale_seconds
        self._is_pid_alive = _default_is_pid_alive if is_pid_alive is None else is_pid_alive
        self._token: str = uuid.uuid4().hex
        self._owner_payload: str = ""
        self.acquired: bool = False

    def _try_create(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        payload = f"{os.getpid()}:{self._token}\n"
        try:
            fd = os.open(str(self.path), flags, 0o644)
        except FileExistsError:
            return False
        try:
            os.write(fd, payload.encode("ascii"))
        finally:
            os.close(fd)
        self._owner_payload = payload
        return True

    def _existing_lock_is_stale(self) -> bool:
        try:
            raw = self.path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return True
        except OSError:
            return False

        pid: int | None = None
        if raw:
            first_token = raw.splitlines()[0].strip().split(":", 1)[0].strip()
            try:
                pid = int(first_token)
            except ValueError:
                pid = None

        if pid is not None:
            alive = self._is_pid_alive(pid)
            if alive is False:
                return True
            if alive is True:
                return False

        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return False
        return age > self.stale_seconds

    def _acquire_reclaim_mutex(self) -> int | None:
        guard_path = self.path.with_name(f"{self.path.name}.guard")
        return _try_acquire_os_lock(guard_path)

    def _cleanup_legacy_reclaim_file(self) -> bool:
        reclaim_path = self.path.with_name(f"{self.path.name}.reclaim")
        try:
            age = time.time() - reclaim_path.stat().st_mtime
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if age <= self.reclaim_stale_seconds:
            return False
        try:
            reclaim_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True

    def acquire(self) -> bool:
        if self._try_create():
            self.acquired = True
            return True

        if not self._existing_lock_is_stale():
            self.acquired = False
            return False

        guard_fd = self._acquire_reclaim_mutex()
        if guard_fd is None:
            self.acquired = False
            return False

        try:
            if not self._cleanup_legacy_reclaim_file():
                self.acquired = False
                return False
            if self._existing_lock_is_stale():
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    self.acquired = False
                    return False
                if self._try_create():
                    self.acquired = True
                    return True
        finally:
            _release_os_lock(guard_fd)

        self.acquired = False
        return False

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            try:
                current = self.path.read_text(encoding="utf-8")
            except OSError:
                return
            if self._owner_payload and current == self._owner_payload:
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
        finally:
            self.acquired = False
            self._owner_payload = ""

    def __enter__(self) -> PidLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


@dataclass
class QuotaWait:
    """A project held while one of its providers is stopped, whatever the kind.

    The source turn anchors probe keys. The kind decides what the notice may
    promise and how often the coordinator is touched; the hour, when there is one,
    can come from a later failure than the source turn.
    """

    since: datetime
    source_session_id: str
    source_turn_id: str
    resume_at: datetime | None
    next_check: datetime
    seen_turn_ids: list[str] = field(default_factory=list)
    probe_seq: int = 0
    resume_source: tuple[datetime, str] | None = None
    notice_pending: bool = False
    kind: ProviderStopKind = ProviderStopKind.UNKNOWN
    provider: str | None = None
    default_provider: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "since": format_utc_timestamp(self.since),
            "source_session_id": self.source_session_id,
            "source_turn_id": self.source_turn_id,
            "resume_at": (
                format_utc_timestamp(self.resume_at) if self.resume_at is not None else None
            ),
            "next_check": format_utc_timestamp(self.next_check),
            "seen_turn_ids": list(self.seen_turn_ids),
            "probe_seq": self.probe_seq,
            "resume_source": (
                [format_utc_timestamp(self.resume_source[0]), self.resume_source[1]]
                if self.resume_source is not None else None
            ),
            "notice_pending": self.notice_pending,
            "kind": self.kind.value,
            "provider": self.provider,
            "default_provider": self.default_provider,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QuotaWait | None:
        try:
            since = parse_utc_timestamp(str(data["since"]))
            next_check = parse_utc_timestamp(str(data["next_check"]))
        except (KeyError, ValueError):
            return None
        resume_raw = data.get("resume_at")
        resume_at: datetime | None = None
        if isinstance(resume_raw, str):
            try:
                resume_at = parse_utc_timestamp(resume_raw)
            except ValueError:
                resume_at = None
        source_turn_id = str(data.get("source_turn_id", ""))
        seen_raw = data.get("seen_turn_ids")
        seen_turn_ids = (
            [i for i in seen_raw if isinstance(i, str)]
            if isinstance(seen_raw, list)
            else []
        )
        if not seen_turn_ids and source_turn_id:
            seen_turn_ids = [source_turn_id]
        resume_source = None
        source_raw = data.get("resume_source")
        if (
            isinstance(source_raw, list)
            and len(source_raw) == 2
            and all(isinstance(part, str) for part in source_raw)
        ):
            try:
                resume_source = (parse_utc_timestamp(source_raw[0]), source_raw[1])
            except ValueError:
                pass
        probe_raw = data.get("probe_seq", 0)
        probe_seq = probe_raw if isinstance(probe_raw, int) and probe_raw >= 0 else 0
        # A wait saved before kinds existed carried only the hour: an hour means
        # quota with a time, no hour means Timbre never knew when it returns.
        kind = _stop_kind(data.get("kind"), resume_at)
        provider_raw = data.get("provider")
        default_raw = data.get("default_provider")
        return cls(
            since=since,
            source_session_id=str(data.get("source_session_id", "")),
            source_turn_id=source_turn_id,
            resume_at=resume_at,
            next_check=next_check,
            seen_turn_ids=seen_turn_ids,
            probe_seq=probe_seq,
            resume_source=resume_source,
            notice_pending=data.get("notice_pending") is True,
            kind=kind,
            provider=provider_raw if isinstance(provider_raw, str) else None,
            default_provider=(
                default_raw if isinstance(default_raw, str) else None
            ),
        )


def _stop_kind(raw: Any, resume_at: datetime | None) -> ProviderStopKind:
    try:
        return ProviderStopKind(raw)
    except ValueError:
        return (
            ProviderStopKind.QUOTA_WITH_TIME
            if resume_at is not None
            else ProviderStopKind.UNKNOWN
        )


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
        if not path.is_file():
            return cls()
        try:
            payload = json.loads(path.read_text(encoding="utf-8").lstrip("\ufeff"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise StateCorruptionError(path, str(exc)) from exc
        if not isinstance(payload, Mapping):
            raise StateCorruptionError(
                path, f"expected JSON object, got {type(payload).__name__}"
            )
        return cls.from_dict(payload)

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


def load_last_foto(path: Path) -> Foto | None:
    """Load the previously saved Foto snapshot, or None if missing/unreadable."""
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8").lstrip("\ufeff"))
        return Foto.from_dict(payload)
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def save_last_foto(path: Path, foto: Foto) -> None:
    """Atomically save a Foto snapshot to disk."""
    atomic_write_json(path, foto.to_dict())
