"""Zero-admin autostart generators and installers for macOS LaunchAgent and Windows schtasks."""

from __future__ import annotations

import ntpath
import os
from dataclasses import dataclass
from pathlib import Path
import plistlib
import posixpath
import sys
from typing import Any

from timbre.guard import CommandRunner, run_guarded
from timbre.store import default_state_dir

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


@dataclass(frozen=True, slots=True)
class AutostartPlan:
    """An install or uninstall as data: what it reports, writes, runs and removes."""

    platform: str
    action: str
    dry_run: bool
    commands: tuple[tuple[str, ...], ...]
    timeout: float
    label: str | None = None
    task_name: str | None = None
    plist_path: Path | None = None
    plist: str | None = None
    ensure_state: Path | None = None
    # Commands whose failure the plan ignores: `launchctl bootout` with no agent loaded.
    optional: frozenset[int] = frozenset()

    def to_dict(self) -> dict[str, Any]:
        """The JSON the CLI prints; its keys and order are what the deploy reads."""
        result: dict[str, Any] = {
            "platform": self.platform,
            "action": self.action,
            "dry_run": self.dry_run,
        }
        if self.platform == "darwin":
            result["label"] = self.label
            result["plist_path"] = str(self.plist_path)
        else:
            result["task_name"] = self.task_name
        if self.action == "install" and self.plist is not None:
            result["plist"] = self.plist
        result["commands"] = [list(argv) for argv in self.commands]
        result["ok"] = True
        return result


def apply(plan: AutostartPlan, runner: CommandRunner | None = None) -> dict[str, Any]:
    """Write the plan's files, run its commands, and report what the host answered."""
    result = plan.to_dict()
    if plan.dry_run:
        return result
    if plan.ensure_state is not None:
        plan.ensure_state.mkdir(parents=True, exist_ok=True)
    if plan.plist is not None and plan.plist_path is not None:
        plan.plist_path.parent.mkdir(parents=True, exist_ok=True)
        plan.plist_path.write_text(plan.plist, encoding="utf-8")
    outcomes = [
        run_guarded(runner, list(argv), plan.timeout, scope="autostart")
        for argv in plan.commands
    ]
    if plan.action == "uninstall" and plan.plist_path is not None:
        try:
            plan.plist_path.unlink()
            result["removed"] = True
        except FileNotFoundError:
            result["removed"] = False
        return result
    answered = [res for index, res in enumerate(outcomes) if index not in plan.optional]
    if answered:
        result["ok"] = answered[-1].returncode == 0
        result["returncode"] = answered[-1].returncode
        result["stderr"] = answered[-1].stderr.strip()
    return result


def plan_install(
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
) -> AutostartPlan:
    """Build the plan that installs the zero-admin autostart definition."""
    target_platform = _normalize_platform(platform)
    resolved_repo = _default_repo_dir() if repo_dir is None else repo_dir
    resolved_home = Path.home() if home_dir is None else home_dir
    resolved_state = (
        default_state_dir(platform=target_platform, home=resolved_home)
        if state_dir is None
        else state_dir
    )

    if target_platform == "darwin":
        plist_xml = render_macos_plist(
            repo_dir=resolved_repo,
            python_bin=sys.executable if python_bin is None else python_bin,
            state_dir=resolved_state,
            home_dir=resolved_home,
            label=label,
            interval_seconds=interval_seconds,
        )
        plist_path = _macos_plist_path(resolved_home, label)
        uid = os.getuid() if hasattr(os, "getuid") else 0
        domain_target = f"gui/{uid}"
        return AutostartPlan(
            platform="darwin",
            action="install",
            dry_run=dry_run,
            commands=(
                ("launchctl", "bootout", f"{domain_target}/{label}"),
                ("launchctl", "bootstrap", domain_target, str(plist_path)),
            ),
            timeout=10.0,
            label=label,
            plist_path=plist_path,
            plist=plist_xml,
            ensure_state=resolved_state,
            optional=frozenset({0}),
        )

    argv = render_windows_schtasks_args(
        repo_dir=resolved_repo,
        pyw_bin=resolve_windows_pyw(python_bin),
        state_dir=resolved_state,
        task_name=task_name,
    )
    return AutostartPlan(
        platform="win32",
        action="install",
        dry_run=dry_run,
        commands=(tuple(argv),),
        timeout=15.0,
        task_name=task_name,
        ensure_state=resolved_state,
    )


def plan_uninstall(
    *,
    platform: str | None = None,
    home_dir: Path | None = None,
    label: str = DEFAULT_MACOS_LABEL,
    task_name: str = DEFAULT_WINDOWS_TASK,
    dry_run: bool = False,
) -> AutostartPlan:
    """Build the plan that removes the zero-admin autostart definition."""
    target_platform = _normalize_platform(platform)
    resolved_home = Path.home() if home_dir is None else home_dir

    if target_platform == "darwin":
        plist_path = _macos_plist_path(resolved_home, label)
        uid = os.getuid() if hasattr(os, "getuid") else 0
        return AutostartPlan(
            platform="darwin",
            action="uninstall",
            dry_run=dry_run,
            commands=(("launchctl", "bootout", f"gui/{uid}/{label}"),),
            timeout=10.0,
            label=label,
            plist_path=plist_path,
        )

    return AutostartPlan(
        platform="win32",
        action="uninstall",
        dry_run=dry_run,
        commands=(tuple(render_windows_uninstall_args(task_name=task_name)),),
        timeout=15.0,
        task_name=task_name,
    )


def install_autostart(
    *, runner: CommandRunner | None = None, **plan_kwargs: Any
) -> dict[str, Any]:
    """Install (or dry-run render) the zero-admin autostart definition."""
    return apply(plan_install(**plan_kwargs), runner)


def uninstall_autostart(
    *, runner: CommandRunner | None = None, **plan_kwargs: Any
) -> dict[str, Any]:
    """Uninstall (or dry-run preview) the zero-admin autostart definition."""
    return apply(plan_uninstall(**plan_kwargs), runner)
