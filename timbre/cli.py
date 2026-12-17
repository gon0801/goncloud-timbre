"""Command-line interface for goncloud-timbre."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
import sys
from typing import Any, NamedTuple, TextIO

from timbre.autostart import (
    install_autostart,
    render_macos_plist,
    render_windows_schtasks_args,
    resolve_windows_pyw,
    uninstall_autostart,
)
from timbre.detector import detect
from timbre.tick import (
    TickConfig,
    TickEnv,
    TickReport,
    run_tick,
    silence_project,
    unsilence_project,
)
from timbre.guard import CommandRunner, Notifier, format_cmdline, make_ssh_telegram_notifier
from timbre.lector import ao_client, read_foto
from timbre.models import (
    CliContractError,
    DaemonOffline,
    DetectorConfig,
    Foto,
    FotoOk,
    Hecho,
    format_utc_timestamp,
)
from timbre.rules import (
    RulesCheckResult,
    RulesSyncResult,
    check_all_project_rules,
    check_project_rules,
    load_rules_bundle,
    sync_all_project_rules,
    sync_project_rules,
)
from timbre.ledger import Baseline
from timbre.report_text import (
    _format_detect_human,
    _format_human,
    _format_plan_human,
    _format_rules_check_human,
    _format_rules_sync_human,
    _format_tick_human,
)
from timbre.store import (
    SilenceStore,
    StateCorruptionError,
    StateDir,
    default_state_dir,
)

EXIT_OK = 0
EXIT_DAEMON_OFFLINE = 2
EXIT_CLI_CONTRACT_ERROR = 3
EXIT_RULES_OUT_OF_SYNC = 4
EXIT_STATE_ERROR = 5

# The status a report can end in and the code its command exits with; `ok` is the default.
_EXIT_BY_STATUS: dict[str, int] = {
    "cli_contract_error": EXIT_CLI_CONTRACT_ERROR,
    "state_error": EXIT_STATE_ERROR,
}

# The one place the `--idle-seconds` / `--stall-seconds` defaults come from.
DETECTOR_DEFAULTS = DetectorConfig()


def _parent(*args: Any, **kwargs: Any) -> argparse.ArgumentParser:
    """A flag shared by several subcommands, defined once (plan §3.1, §7 PR10)."""
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(*args, **kwargs)
    return parent


class _Ctx(NamedTuple):
    """Everything a command is handed: its parsed flags, its output and its capabilities."""

    args: argparse.Namespace
    out: TextIO
    runner: CommandRunner | None = None
    notifier: Notifier | None = None
    ao_bin: str | None = None
    gh_bin: str | None = None


class _Cmd(NamedTuple):
    name: str
    help: str
    parents: tuple[str, ...] = ()
    args: Callable[[argparse.ArgumentParser], None] | None = None
    sub: tuple[str, tuple[_Cmd, ...]] | None = None
    handler: Callable[[_Ctx], int] | None = None

    def run(self, ctx: _Ctx) -> int:
        """Run this command, or the nested one the flags named; 1 when it cannot."""
        if self.sub is not None:
            dest, nested = self.sub
            return run_named(nested, getattr(ctx.args, dest), ctx)
        return 1 if self.handler is None else self.handler(ctx)


def run_named(specs: tuple[_Cmd, ...], name: str, ctx: _Ctx) -> int:
    """The one row of `specs` that answers `name`, run against `ctx`."""
    for spec in specs:
        if spec.name == name:
            return spec.run(ctx)
    return 1


def _detector_config(args: argparse.Namespace) -> DetectorConfig:
    """The thresholds this run was given; `DetectorConfig` owns their defaults."""
    return DetectorConfig(
        worker_idle_seconds=args.idle_seconds,
        worker_stall_seconds=args.stall_seconds,
    )


def _parents() -> dict[str, argparse.ArgumentParser]:
    def pair(key: str, *args: Any, **kw: Any) -> dict[str, argparse.ArgumentParser]:
        return {key: _parent(*args, **kw), key + "_s": _parent(*args, **{**kw, "default": argparse.SUPPRESS})}

    p: dict[str, argparse.ArgumentParser] = {}
    p.update(pair("json", "--json", action="store_true", dest="as_json", help="Emit JSON."))
    p.update(pair("state", "--state-dir", default=None, help="Override state directory."))
    p.update(pair("rules_dir", "--rules-dir", default=None, help="Override directory containing orchestrator.md and worker.md."))
    p.update(pair("platform", "--platform", choices=("darwin", "win32"), default=None, help="Target platform (default: current platform)."))
    p.update(pair("repo", "--repo-dir", default=None, help="Override repository directory."))
    p["machine"] = _parent("--machine", default=None, help="Override machine name.")
    p["cache"] = _parent("--cache-path", default=None, help="Optional path to atomic JSON cache for project_id -> github_repo.")
    p["replace"] = _parent("--replace", action="store_true", default=False, help="Compare against or replace the entire rules text instead of preserving project notes.")
    p["dry_run"] = _parent("--dry-run", action="store_true", default=False, help="Preview changes without writing files or invoking system schedulers.")
    p["dry_run_s"] = _parent("--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview without modifying the host.")
    p["idle"] = _parent("--idle-seconds", type=int, default=DETECTOR_DEFAULTS.worker_idle_seconds, help=f"Threshold in seconds before an idle worker emits F1_worker_idle (default: {DETECTOR_DEFAULTS.worker_idle_seconds}).")
    p["stall"] = _parent("--stall-seconds", type=int, default=DETECTOR_DEFAULTS.worker_stall_seconds, help=f"Seconds without a new transcript entry before an open worker turn counts as hung (default: {DETECTOR_DEFAULTS.worker_stall_seconds}).")
    return p


def _detect_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--foto", default=None, help="Optional path to a saved Foto JSON file (skips live AO/GitHub reads).")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--state-dir", default=None, help="Directory with state.json and silence.json: print the plan a dry-run tick would deliver, without writing anything. Exclusive with --prev-foto, whose baseline the disk already holds.")
    group.add_argument("--prev-foto", default=None, help="Optional path to a previous Foto JSON file for transition detection (F2b).")


def _tick_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--only-project", action="append", dest="only_projects", default=None, help="Restrict dispatch to specified project ID (repeatable).")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate detections and guard checks without sending or mutating state.")
    parser.add_argument("--ssh-host", default="goncloud", help="SSH host alias used for Telegram delivery (default: goncloud).")


def _silence_add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project_id", help="Project ID to silence.")
    parser.add_argument("--reason", default="manual", help="Silence reason (default: manual).")


def _silence_rm_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project_id", help="Project ID to unsilence.")


def _rules_check_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project_id", nargs="?", default=None, help="AO project ID.")
    parser.add_argument("--all", action="store_true", default=False, help="Check every AO project on this machine.")


def _rules_sync_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project_id", nargs="?", default=None, help="AO project ID.")
    parser.add_argument("--all", action="store_true", default=False, help="Sync every AO project on this machine.")
    parser.add_argument("--dry-run", action="store_true", default=False, help="Preview the exact set-config argv without applying changes.")
    parser.add_argument("--notify-live", action="store_true", default=False, help="Tell live coordinators to reread their rules even if AO was already in sync.")


def _emit_plan_report(args: argparse.Namespace, report: TickReport, out: TextIO) -> int:
    """Print the rehearsal's report: the same actions sheet a dry-run tick prints."""
    if args.as_json:
        _write_json(
            out,
            {
                "status": report.status,
                "machine": report.machine,
                "ao_version": report.ao_version,
                "hechos_count": report.hechos_count,
                "actions": list(report.actions),
            },
            indent=2,
        )
    else:
        out.write(
            _format_plan_human(
                report.machine, report.ao_version, report.hechos_count, report.actions
            )
        )
        out.write("\n")
    return _EXIT_BY_STATUS.get(report.status, EXIT_OK)


def _emit_plan(
    args: argparse.Namespace,
    runner: CommandRunner | None,
    ao_bin: str | None,
    gh_bin: str | None,
    out: TextIO,
) -> int:
    """`timbre detect --state-dir`: rehearse a tick over the stored state, writing nothing.

    It builds the same `TickEnv` a dry-run tick builds, with the same config and the
    same outlet, so the printed actions are the tick's — including the early phase a
    v1 state found again earns, a read that stops it (the contract Telegram a rehearsal
    previews) and a stored Foto, whose provider hint is never fetched from AO.

    It exits like the tick it rehearses, not like the standalone detector: a rehearsal
    that finds AO down is silent and returns 0, as the scheduled tick is.
    """
    env = TickEnv.build(
        Path(args.state_dir),
        machine=args.machine,
        runner=runner,
        notifier=None,
        ao_bin=ao_bin,
        gh_bin=gh_bin,
        config=TickConfig(
            detector=_detector_config(args),
            dry_run=True,
        ),
        now=None,
    )
    if args.foto is not None:
        try:
            foto = _load_foto_file(args.foto)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            # The stored state keeps its place: a corrupt `state.json` (exit 5) is
            # reported before a broken `--foto` (exit 1), as it always was.
            if env.load() is None:
                return _emit_state_error(env.error, as_json=args.as_json, out=out)
            _write_json(out, {"status": "input_error", "path": args.foto, "detail": str(exc)})
            return 1
        # The saved snapshot carries the machine the alert would name.
        env.machine = foto.machine
        report = env.run(
            read=lambda: FotoOk(foto),
            # A stored Foto must not depend on today's AO configuration.
            default_provider=lambda _pid, _role: None,
        )
    else:
        report = env.run()
    if report.status == "state_error" and env.error is not None:
        return _emit_state_error(env.error, as_json=args.as_json, out=out)
    return _emit_plan_report(args, report, out)


def _load_foto_file(path_str: str) -> Foto:
    raw = Path(path_str).read_text(encoding="utf-8")
    payload = json.loads(raw.lstrip("\ufeff"))
    return Foto.from_dict(payload)


def _is_utf8_stream(stream: TextIO) -> bool:
    encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
    return encoding in ("", "utf8")


def _write_json(out: TextIO, payload: Any, *, indent: int | None = None) -> None:
    raw_stream = out._stream if isinstance(out, _SafeTextWriter) else out
    ensure_ascii = not _is_utf8_stream(raw_stream)
    text = json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii) + "\n"
    try:
        raw_stream.write(text)
    except UnicodeEncodeError:
        raw_stream.write(json.dumps(payload, indent=indent, ensure_ascii=True) + "\n")


def _emit_read_error(outcome: DaemonOffline | CliContractError, out: TextIO) -> int:
    if isinstance(outcome, DaemonOffline):
        _write_json(out, {"status": "daemon_offline", "reason": outcome.reason})
        return EXIT_DAEMON_OFFLINE

    _write_json(
        out,
        {
            "status": "cli_contract_error",
            "ao_version": outcome.ao_version,
            "command": outcome.command,
            "detail": outcome.detail,
        },
    )
    return EXIT_CLI_CONTRACT_ERROR


def _emit_silence_busy(args: argparse.Namespace, state_dir: Path, out: TextIO) -> int:
    if args.as_json:
        _write_json(
            out,
            {
                "status": "busy",
                "action": "busy",
                "project_id": args.project_id,
                "detail": "timbre lock is currently held by an active tick; retry once it finishes",
            },
            indent=2,
        )
    else:
        out.write(
            f"busy: timbre lock is held for {state_dir}; retry once the active tick finishes\n"
        )
    return 1


def _emit_state_error(exc: StateCorruptionError, *, as_json: bool, out: TextIO) -> int:
    if as_json:
        _write_json(
            out,
            {
                "status": "state_error",
                "path": str(exc.path),
                "detail": exc.detail,
            },
            indent=2,
        )
    else:
        out.write(f"state_error: {exc.path} ({exc.detail})\n")
    return EXIT_STATE_ERROR


def _handle_silence(ctx: _Ctx) -> int:
    args, out = ctx.args, ctx.out
    state_dir = Path(args.state_dir) if args.state_dir is not None else default_state_dir()
    if args.silence_cmd == "ls":
        return _silence_ls(args, StateDir(state_dir).silence, out)
    if args.silence_cmd == "add":
        return _silence_add(args, state_dir, out)
    if args.silence_cmd == "rm":
        return _silence_rm(args, state_dir, out)
    return 1


def _silence_ls(args: argparse.Namespace, silence_path: Path, out: TextIO) -> int:
    try:
        store = SilenceStore.load(silence_path)
    except StateCorruptionError as exc:
        return _emit_state_error(exc, as_json=args.as_json, out=out)
    entries = store.list_entries()
    if args.as_json:
        _write_json(out, {"entries": entries}, indent=2)
    elif not entries:
        out.write("(none)\n")
    else:
        for pid, info in entries.items():
            out.write(f"{pid}  since={info.get('since', '')}  reason={info.get('reason', '')}\n")
    return EXIT_OK


def _silence_add(args: argparse.Namespace, state_dir: Path, out: TextIO) -> int:
    try:
        result = silence_project(state_dir, args.project_id, args.reason)
    except StateCorruptionError as exc:
        return _emit_state_error(exc, as_json=args.as_json, out=out)
    if result.status == "busy":
        return _emit_silence_busy(args, state_dir, out)
    entry = result.entry
    if args.as_json:
        _write_json(out, {"action": "added", "project_id": args.project_id, "entry": entry}, indent=2)
    else:
        out.write(f"silenced {args.project_id} (reason={entry['reason']}, since={entry['since']})\n")
    return EXIT_OK


def _silence_rm(args: argparse.Namespace, state_dir: Path, out: TextIO) -> int:
    try:
        result = unsilence_project(state_dir, args.project_id)
    except StateCorruptionError as exc:
        return _emit_state_error(exc, as_json=args.as_json, out=out)
    if result.status == "busy":
        return _emit_silence_busy(args, state_dir, out)
    removed = result.status == "removed"
    if args.as_json:
        _write_json(
            out,
            {"action": "removed" if removed else "not_found", "project_id": args.project_id},
            indent=2,
        )
    else:
        if removed:
            out.write(f"unsilenced {args.project_id}\n")
        else:
            out.write(f"not silenced: {args.project_id}\n")
    return EXIT_OK if removed else 1


def _handle_autostart(ctx: _Ctx) -> int:
    args, out = ctx.args, ctx.out
    host_platform = "darwin" if sys.platform == "darwin" else "win32"
    target_platform = args.platform or host_platform
    is_host = target_platform == host_platform
    repo_dir = (
        (Path(args.repo_dir).resolve() if is_host else Path(args.repo_dir))
        if args.repo_dir is not None
        else Path(__file__).resolve().parent.parent
    )
    home_dir = Path.home()
    state_dir = (
        (Path(args.state_dir).resolve() if is_host else Path(args.state_dir))
        if args.state_dir is not None
        else default_state_dir(platform=target_platform, home=home_dir)
    )

    if args.autostart_cmd == "render":
        if target_platform == "darwin":
            plist_xml = render_macos_plist(
                repo_dir=repo_dir,
                python_bin=sys.executable,
                state_dir=state_dir,
                home_dir=home_dir,
            )
            if args.as_json:
                _write_json(out, {"platform": "darwin", "plist": plist_xml}, indent=2)
            else:
                out.write(plist_xml)
                if not plist_xml.endswith("\n"):
                    out.write("\n")
            return EXIT_OK

        argv = render_windows_schtasks_args(
            repo_dir=repo_dir,
            pyw_bin=resolve_windows_pyw(None),
            state_dir=state_dir,
        )
        if args.as_json:
            _write_json(
                out,
                {"platform": "win32", "args": argv, "command": format_cmdline(argv)},
                indent=2,
            )
        else:
            out.write(format_cmdline(argv) + "\n")
        return EXIT_OK

    if args.autostart_cmd == "install":
        res: dict[str, Any] = install_autostart(
            platform=target_platform,
            repo_dir=repo_dir,
            state_dir=state_dir,
            home_dir=home_dir,
            dry_run=args.dry_run,
            runner=ctx.runner,
        )
    elif args.autostart_cmd == "uninstall":
        res = uninstall_autostart(
            platform=target_platform,
            home_dir=home_dir,
            dry_run=args.dry_run,
            runner=ctx.runner,
        )
    else:
        return 1

    if args.as_json:
        _write_json(out, res, indent=2)
    else:
        if "plist" in res and res.get("dry_run"):
            out.write(str(res["plist"]))
            if not str(res["plist"]).endswith("\n"):
                out.write("\n")
        for cmd in res.get("commands", []):
            out.write(format_cmdline(cmd) + "\n")
    return EXIT_OK if res.get("ok") else 1


def _emit_rules_error(out: TextIO, exc: Exception) -> None:
    _write_json(out, {"status": "rules_error", "detail": str(exc)})


def _handle_rules(ctx: _Ctx) -> int:
    args, out = ctx.args, ctx.out
    rules_dir = Path(args.rules_dir) if args.rules_dir is not None else None

    if args.rules_cmd == "show":
        try:
            bundle = load_rules_bundle(rules_dir)
        except (OSError, ValueError) as exc:
            _emit_rules_error(out, exc)
            return 1

        if args.as_json:
            _write_json(out, bundle.to_dict(), indent=2)
        else:
            out.write("=== ORCHESTRATOR RULES ===\n")
            out.write(bundle.orchestrator_rules)
            out.write("\n\n=== WORKER RULES ===\n")
            out.write(bundle.agent_rules)
            out.write("\n")
        return EXIT_OK

    if args.rules_cmd not in ("check", "sync"):
        return 1

    if bool(args.all) == (args.project_id is not None):
        sys.stderr.write(
            f"timbre rules {args.rules_cmd}: error: pass either project_id or --all\n"
        )
        raise SystemExit(2)

    if args.all:
        try:
            if args.rules_cmd == "check":
                outcomes: Any = check_all_project_rules(
                    rules_dir=rules_dir,
                    replace_all=args.replace,
                    runner=ctx.runner,
                    ao_bin=ctx.ao_bin,
                )
            else:
                outcomes = sync_all_project_rules(
                    rules_dir=rules_dir,
                    replace_all=args.replace,
                    dry_run=args.dry_run,
                    notify_live=args.notify_live,
                    state_dir=Path(args.state_dir) if args.state_dir is not None else None,
                    runner=ctx.runner,
                    ao_bin=ctx.ao_bin,
                )
        except (OSError, ValueError) as exc:
            _emit_rules_error(out, exc)
            return 1

        if isinstance(outcomes, (DaemonOffline, CliContractError)):
            return _emit_read_error(outcomes, out)

        if args.as_json:
            if args.rules_cmd == "check":
                payload = {
                    "in_sync": all(item.in_sync for item in outcomes),
                    "projects": [item.to_dict() for item in outcomes],
                }
            else:
                payload = {
                    "changed": any(item.changed for item in outcomes),
                    "dry_run": args.dry_run,
                    "projects": [item.to_dict() for item in outcomes],
                }
            _write_json(out, payload, indent=2)
        else:
            formatter = (
                _format_rules_check_human
                if args.rules_cmd == "check"
                else _format_rules_sync_human
            )
            for item in outcomes:
                out.write(formatter(item))
                out.write("\n")
        if args.rules_cmd == "sync":
            return EXIT_OK
        return EXIT_OK if all(item.in_sync for item in outcomes) else EXIT_RULES_OUT_OF_SYNC

    try:
        if args.rules_cmd == "check":
            outcome = check_project_rules(
                args.project_id,
                rules_dir=rules_dir,
                replace_all=args.replace,
                runner=ctx.runner,
                ao_bin=ctx.ao_bin,
            )
        else:
            outcome = sync_project_rules(
                args.project_id,
                rules_dir=rules_dir,
                replace_all=args.replace,
                dry_run=args.dry_run,
                notify_live=args.notify_live,
                state_dir=Path(args.state_dir) if args.state_dir is not None else None,
                runner=ctx.runner,
                ao_bin=ctx.ao_bin,
            )
    except (OSError, ValueError) as exc:
        _emit_rules_error(out, exc)
        return 1

    if isinstance(outcome, (DaemonOffline, CliContractError)):
        return _emit_read_error(outcome, out)

    if args.as_json:
        _write_json(out, outcome.to_dict(), indent=2)
    else:
        formatter = (
            _format_rules_check_human if args.rules_cmd == "check" else _format_rules_sync_human
        )
        out.write(formatter(outcome))
        out.write("\n")
    if args.rules_cmd == "sync":
        return EXIT_OK
    return EXIT_OK if outcome.in_sync else EXIT_RULES_OUT_OF_SYNC


class _SafeTextWriter:
    """Wrap a TextIO stream so narrow console encodings never crash on Unicode output."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        try:
            return self._stream.write(text)
        except UnicodeEncodeError:
            encoding = getattr(self._stream, "encoding", None) or "ascii"
            safe_text = text.encode(encoding, errors="backslashreplace").decode(encoding)
            return self._stream.write(safe_text)

    def flush(self) -> None:
        if hasattr(self._stream, "flush"):
            self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _prepare_output_stream(stdout: TextIO | None) -> TextIO:
    if stdout is None:
        out: TextIO = sys.stdout
        encoding = (getattr(out, "encoding", "") or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(out, "reconfigure"):
            try:
                out.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
            except (AttributeError, OSError, ValueError):
                pass
        return _SafeTextWriter(out)  # type: ignore[return-value]
    return _SafeTextWriter(stdout)  # type: ignore[return-value]


def _handle_read(ctx: _Ctx) -> int:
    args, out = ctx.args, ctx.out
    client = ao_client(ctx.runner, ctx.ao_bin)
    if isinstance(client, DaemonOffline):
        return _emit_read_error(client, out)
    outcome = read_foto(
        client,
        machine=args.machine,
        gh_bin=ctx.gh_bin,
        repo_cache_path=args.cache_path,
    )
    if isinstance(outcome, FotoOk):
        if args.as_json:
            _write_json(out, outcome.foto.to_dict(), indent=2)
        else:
            out.write(_format_human(outcome.foto))
            out.write("\n")
        return EXIT_OK
    return _emit_read_error(outcome, out)


def _handle_detect(ctx: _Ctx) -> int:
    args, out = ctx.args, ctx.out
    if args.state_dir is not None:
        return _emit_plan(args, ctx.runner, ctx.ao_bin, ctx.gh_bin, out)
    prev_foto: Foto | None = None
    if args.prev_foto is not None:
        try:
            prev_foto = _load_foto_file(args.prev_foto)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _write_json(out, {"status": "input_error", "path": args.prev_foto, "detail": str(exc)})
            return 1
    if args.foto is not None:
        try:
            curr_foto = _load_foto_file(args.foto)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _write_json(out, {"status": "input_error", "path": args.foto, "detail": str(exc)})
            return 1
    else:
        client = ao_client(ctx.runner, ctx.ao_bin)
        if isinstance(client, DaemonOffline):
            return _emit_read_error(client, out)
        outcome = read_foto(
            client,
            machine=args.machine,
            gh_bin=ctx.gh_bin,
            repo_cache_path=args.cache_path,
        )
        if not isinstance(outcome, FotoOk):
            return _emit_read_error(outcome, out)
        curr_foto = outcome.foto
    hechos = detect(
        curr_foto,
        baseline=Baseline.from_foto(prev_foto),
        config=_detector_config(args),
    ).hechos
    if args.as_json:
        payload = {
            "captured_at": format_utc_timestamp(curr_foto.captured_at),
            "machine": curr_foto.machine,
            "ao_version": curr_foto.ao_version,
            "hechos": [h.to_dict() for h in hechos],
        }
        _write_json(out, payload, indent=2)
    else:
        out.write(_format_detect_human(curr_foto, hechos))
        out.write("\n")
    return EXIT_OK


def _handle_tick(ctx: _Ctx) -> int:
    args, out = ctx.args, ctx.out
    state_dir = Path(args.state_dir) if args.state_dir is not None else default_state_dir()
    only_projects = frozenset(args.only_projects) if args.only_projects else None
    active_notifier = (
        ctx.notifier
        if ctx.notifier is not None
        else make_ssh_telegram_notifier(ssh_host=args.ssh_host)
    )
    report = run_tick(
        state_dir=state_dir,
        machine=args.machine,
        runner=ctx.runner,
        notifier=active_notifier,
        ao_bin=ctx.ao_bin,
        gh_bin=ctx.gh_bin,
        config=TickConfig(
            detector=_detector_config(args),
            only_projects=only_projects,
            dry_run=args.dry_run,
        ),
    )
    if args.as_json:
        _write_json(out, report.to_dict(), indent=2)
    elif report.status != "daemon_offline":
        out.write(_format_tick_human(report))
        out.write("\n")
    return _EXIT_BY_STATUS.get(report.status, EXIT_OK)


_SILENCE_COMMANDS: tuple[_Cmd, ...] = (
    _Cmd("ls", "List silenced projects.", ("state_s", "json_s"), handler=_handle_silence),
    _Cmd("add", "Silence a project.", ("state_s", "json_s"), _silence_add_args, handler=_handle_silence),
    _Cmd("rm", "Unsilence a project.", ("state_s", "json_s"), _silence_rm_args, handler=_handle_silence),
)

_AUTOSTART_COMMANDS: tuple[_Cmd, ...] = tuple(
    _Cmd(name, text, ("platform_s", "dry_run_s", "state_s", "repo_s", "json_s"), handler=_handle_autostart)
    for name, text in (
        ("render", "Render the LaunchAgent plist or Windows schtasks command."),
        ("install", "Install the LaunchAgent or Windows scheduled task."),
        ("uninstall", "Remove the LaunchAgent or Windows scheduled task."),
    )
)

_RULES_COMMANDS: tuple[_Cmd, ...] = (
    _Cmd("show", "Show the versioned orchestrator and worker rules.", ("rules_dir_s", "json_s"), handler=_handle_rules),
    _Cmd("check", "Check whether an AO project's rules match the versioned Timbre rules.", ("rules_dir_s", "replace", "json_s"), _rules_check_args, handler=_handle_rules),
    _Cmd("sync", "Safely sync versioned Timbre rules into an AO project using field flags only.", ("rules_dir_s", "replace", "json_s", "state"), _rules_sync_args, handler=_handle_rules),
)

_ROOT_COMMANDS: tuple[_Cmd, ...] = (
    _Cmd("read", "Capture a read-only Foto snapshot from Agent Orchestrator and GitHub.", ("json", "machine", "cache"), handler=_handle_read),
    _Cmd("detect", "Run the pure F1-F5 detector on a live Foto or saved Foto JSON file(s).", ("json", "cache", "machine", "idle", "stall"), _detect_args, handler=_handle_detect),
    _Cmd("tick", "Run one guarded Timbre tick (read, detect, dispatch, persist).", ("json", "state", "machine", "idle", "stall"), _tick_args, handler=_handle_tick),
    _Cmd("silence", "Manage silenced projects in silence.json.", ("state", "json"), sub=("silence_cmd", _SILENCE_COMMANDS)),
    _Cmd("autostart", "Render, install, or uninstall zero-admin autostart definitions.", ("platform", "dry_run", "state", "repo", "json"), sub=("autostart_cmd", _AUTOSTART_COMMANDS)),
    _Cmd("rules", "Show, check, or safely sync versioned Timbre rules with AO projects.", ("rules_dir", "json"), sub=("rules_cmd", _RULES_COMMANDS)),
)


def _add_commands(subparsers: Any, specs: tuple[_Cmd, ...], parents: dict[str, argparse.ArgumentParser]) -> None:
    for spec in specs:
        parser = subparsers.add_parser(spec.name, help=spec.help, parents=[parents[key] for key in spec.parents])
        if spec.args is not None:
            spec.args(parser)
        if spec.sub is not None:
            dest, nested = spec.sub
            _add_commands(parser.add_subparsers(dest=dest, required=True), nested, parents)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="timbre",
        description="Observer, F1-F5 detector, and guarded dispatcher for Agent Orchestrator.",
    )
    _add_commands(parser.add_subparsers(dest="command", required=True), _ROOT_COMMANDS, _parents())
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner | None = None,
    notifier: Notifier | None = None,
    ao_bin: str | None = None,
    gh_bin: str | None = None,
    stdout: TextIO | None = None,
) -> int:
    """The CLI's one entry point: parse, then hand the named row its context."""
    args = _build_parser().parse_args(argv)
    out = _prepare_output_stream(stdout)
    ctx = _Ctx(
        args=args,
        out=out,
        runner=runner,
        notifier=notifier,
        ao_bin=ao_bin,
        gh_bin=gh_bin,
    )
    return run_named(_ROOT_COMMANDS, args.command, ctx)
