"""Zero-admin autostart generators and installers for macOS LaunchAgent and Windows schtasks."""

from __future__ import annotations

import ntpath
import os
from pathlib import Path
import plistlib
import posixpath
import sys
from typing import Any

from timbre.guard import CommandRunner, run_guarded, run_subprocess
from timbre.state import default_state_dir

DEFAULT_MACOS_LABEL = "ai.goncloud.timbre"
DEFAULT_WINDOWS_TASK = "GoncloudTimbre"
DEFAULT_INTERVAL_SECONDS = 60


def render_macos_plist(
    *,
    repo_dir: Path,
    python_bin: str,
    state_dir: Path,
    home_dir: Path,
    label: str = DEFAULT_MACOS_LABEL,
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
) -> str:
    """Render a valid macOS LaunchAgent plist running `timbre tick` every interval_seconds."""
    local_bin = posixpath.join(home_dir.as_posix(), ".local", "bin")
    env_path = f"/opt/homebrew/bin:{local_bin}:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    plist_data: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": [
            python_bin,
            "-m",
            "timbre",
            "tick",
            "--state-dir",
            str(state_dir),
        ],
        "WorkingDirectory": str(repo_dir),
        "StartInterval": int(interval_seconds),
        "RunAtLoad": True,
        "StandardOutPath": str(state_dir / "launchd.stdout.log"),
        "StandardErrorPath": str(state_dir / "launchd.stderr.log"),
        "EnvironmentVariables": {
            "HOME": str(home_dir),
            "PATH": env_path,
            "PYTHONPATH": str(repo_dir),
        },
    }
    return plistlib.dumps(plist_data, sort_keys=True).decode("utf-8")


def render_windows_schtasks_args(
    *,
    repo_dir: Path,
    pyw_bin: str = "pyw.exe",
    state_dir: Path | None = None,
    task_name: str = DEFAULT_WINDOWS_TASK,
) -> list[str]:
    """Build zero-admin Windows schtasks /Create argv under the 261-char /TR limit."""
    script_path = ntpath.join(str(repo_dir), "run_tick.py")
    tr_parts = [f'"{pyw_bin}"', f'"{script_path}"']
    if state_dir is not None:
        tr_parts.extend(["--state-dir", f'"{state_dir}"'])
    tr_value = " ".join(tr_parts)
    return [
        "schtasks",
        "/Create",
        "/F",
        "/SC",
        "MINUTE",
        "/MO",
        "1",
        "/RL",
        "LIMITED",
        "/TN",
        task_name,
        "/TR",
        tr_value,
    ]


def render_windows_uninstall_args(
    task_name: str = DEFAULT_WINDOWS_TASK,
) -> list[str]:
    """Build Windows schtasks /Delete argv to remove the scheduled task."""
    return ["schtasks", "/Delete", "/F", "/TN", task_name]


def _normalize_platform(platform: str | None) -> str:
    raw = sys.platform if platform is None else platform
    if raw == "darwin":
        return "darwin"
    if raw.startswith("win"):
        return "win32"
    raise ValueError(f"unsupported autostart platform: {raw!r} (expected 'darwin' or 'win32')")


def _default_repo_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _macos_plist_path(home_dir: Path, label: str) -> Path:
    return home_dir / "Library" / "LaunchAgents" / f"{label}.plist"


def resolve_windows_pyw(python_bin: str | None = None) -> str:
    if python_bin is not None:
        return python_bin
    if sys.platform.startswith("win"):
        candidate = Path(sys.executable).with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return "pyw.exe"


def install_autostart(
    *,
    platform: str | None = None,
    repo_dir: Path | None = None,
    state_dir: Path | None = None,
    python_bin: str | None = None,
    home_dir: Path | None = None,
    label: str = DEFAULT_MACOS_LABEL,
    task_name: str = DEFAULT_WINDOWS_TASK,
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
    dry_run: bool = False,
    runner: CommandRunner = run_subprocess,
) -> dict[str, Any]:
    """Install (or dry-run render) the zero-admin autostart definition."""
    target_platform = _normalize_platform(platform)
    resolved_repo = _default_repo_dir() if repo_dir is None else repo_dir
    resolved_home = Path.home() if home_dir is None else home_dir
    resolved_state = (
        default_state_dir(platform=target_platform, home=resolved_home)
        if state_dir is None
        else state_dir
    )

    if target_platform == "darwin":
        resolved_python = sys.executable if python_bin is None else python_bin
        plist_xml = render_macos_plist(
            repo_dir=resolved_repo,
            python_bin=resolved_python,
            state_dir=resolved_state,
            home_dir=resolved_home,
            label=label,
            interval_seconds=interval_seconds,
        )
        plist_path = _macos_plist_path(resolved_home, label)
        uid = os.getuid() if hasattr(os, "getuid") else 0
        domain_target = f"gui/{uid}"
        commands = [
            ["launchctl", "bootout", f"{domain_target}/{label}"],
            ["launchctl", "bootstrap", domain_target, str(plist_path)],
        ]
        result: dict[str, Any] = {
            "platform": "darwin",
            "action": "install",
            "dry_run": dry_run,
            "label": label,
            "plist_path": str(plist_path),
            "plist": plist_xml,
            "commands": commands,
            "ok": True,
        }
        if dry_run:
            return result

        resolved_state.mkdir(parents=True, exist_ok=True)
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_text(plist_xml, encoding="utf-8")
        # Ignore bootout errors if the agent was not previously loaded
        run_guarded(runner, commands[0], 10.0, scope="autostart")
        boot = run_guarded(runner, commands[1], 10.0, scope="autostart")
        result["ok"] = boot.returncode == 0
        result["returncode"] = boot.returncode
        result["stderr"] = boot.stderr.strip()
        return result

    resolved_pyw = resolve_windows_pyw(python_bin)
    argv = render_windows_schtasks_args(
        repo_dir=resolved_repo,
        pyw_bin=resolved_pyw,
        state_dir=resolved_state,
        task_name=task_name,
    )
    result = {
        "platform": "win32",
        "action": "install",
        "dry_run": dry_run,
        "task_name": task_name,
        "commands": [argv],
        "ok": True,
    }
    if dry_run:
        return result

    resolved_state.mkdir(parents=True, exist_ok=True)
    cmd_res = run_guarded(runner, argv, 15.0, scope="autostart")
    result["ok"] = cmd_res.returncode == 0
    result["returncode"] = cmd_res.returncode
    result["stderr"] = cmd_res.stderr.strip()
    return result


def uninstall_autostart(
    *,
    platform: str | None = None,
    home_dir: Path | None = None,
    label: str = DEFAULT_MACOS_LABEL,
    task_name: str = DEFAULT_WINDOWS_TASK,
    dry_run: bool = False,
    runner: CommandRunner = run_subprocess,
) -> dict[str, Any]:
    """Uninstall (or dry-run preview) the zero-admin autostart definition."""
    target_platform = _normalize_platform(platform)
    resolved_home = Path.home() if home_dir is None else home_dir

    if target_platform == "darwin":
        plist_path = _macos_plist_path(resolved_home, label)
        uid = os.getuid() if hasattr(os, "getuid") else 0
        cmd = ["launchctl", "bootout", f"gui/{uid}/{label}"]
        result: dict[str, Any] = {
            "platform": "darwin",
            "action": "uninstall",
            "dry_run": dry_run,
            "label": label,
            "plist_path": str(plist_path),
            "commands": [cmd],
            "ok": True,
        }
        if dry_run:
            return result

        run_guarded(runner, cmd, 10.0, scope="autostart")
        removed = False
        try:
            plist_path.unlink()
            removed = True
        except FileNotFoundError:
            removed = False
        result["removed"] = removed
        return result

    argv = render_windows_uninstall_args(task_name=task_name)
    result = {
        "platform": "win32",
        "action": "uninstall",
        "dry_run": dry_run,
        "task_name": task_name,
        "commands": [argv],
        "ok": True,
    }
    if dry_run:
        return result

    cmd_res = run_guarded(runner, argv, 15.0, scope="autostart")
    result["ok"] = cmd_res.returncode == 0
    result["returncode"] = cmd_res.returncode
    result["stderr"] = cmd_res.stderr.strip()
    return result
