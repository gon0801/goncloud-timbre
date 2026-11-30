"""Command-line interface for goncloud-timbre."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any, TextIO

from timbre.autostart import (
    install_autostart,
    render_macos_plist,
    render_windows_schtasks_args,
    resolve_windows_pyw,
    uninstall_autostart,
)
from timbre.detector import detect
from timbre.tick import TickConfig, TickReport, run_tick
from timbre.delivery import Notifier, make_ssh_telegram_notifier
from timbre.decide import (
    DavidAlert,
    Plan,
    decide,
    fact_client_message_id,
    format_notice_message,
)
from timbre.ao import AO_READ_TIMEOUT_SECONDS, AoClient
from timbre.guard import CommandRunner, format_cmdline
from timbre.lector import read_foto, resolve_ao_binary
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
    check_project_rules,
    load_rules_bundle,
    sync_project_rules,
)
from timbre.ledger import Baseline, Ledger
from timbre.state import (
    PidLock,
    SilenceStore,
    StateCorruptionError,
    atomic_write_json,
    default_state_dir,
)

EXIT_OK = 0
EXIT_DAEMON_OFFLINE = 2
EXIT_CLI_CONTRACT_ERROR = 3
EXIT_RULES_OUT_OF_SYNC = 4
EXIT_STATE_ERROR = 5


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="timbre",
        description="Observer, F1-F5 detector, and guarded dispatcher for Agent Orchestrator.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # --- read ---
    read_parser = subparsers.add_parser(
        "read",
        help="Capture a read-only Foto snapshot from Agent Orchestrator and GitHub.",
    )
    read_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the Foto payload as JSON.",
    )
    read_parser.add_argument(
        "--machine",
        default=None,
        help="Override machine name recorded in Foto.",
    )
    read_parser.add_argument(
        "--cache-path",
        default=None,
        help="Optional path to atomic JSON cache for project_id -> github_repo.",
    )

    # --- detect ---
    detect_parser = subparsers.add_parser(
        "detect",
        help="Run the pure F1-F5 detector on a live Foto or saved Foto JSON file(s).",
    )
    detect_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit detected hechos as JSON.",
    )
    detect_parser.add_argument(
        "--foto",
        default=None,
        help="Optional path to a saved Foto JSON file (skips live AO/GitHub reads).",
    )
    detect_parser.add_argument(
        "--prev-foto",
        default=None,
        help="Optional path to a previous Foto JSON file for transition detection (F2b).",
    )
    detect_parser.add_argument(
        "--state-dir",
        default=None,
        help=(
            "Directory with state.json and silence.json: print the plan a dry-run tick "
            "would deliver, without writing anything."
        ),
    )
    detect_parser.add_argument(
        "--machine",
        default=None,
        help="Override machine name recorded in Foto when reading live.",
    )
    detect_parser.add_argument(
        "--cache-path",
        default=None,
        help="Optional path to atomic JSON cache for project_id -> github_repo when reading live.",
    )
    detect_parser.add_argument(
        "--idle-seconds",
        type=int,
        default=120,
        help="Threshold in seconds before an idle worker emits F1_worker_idle (default: 120).",
    )
    detect_parser.add_argument(
        "--stall-seconds",
        type=int,
        default=600,
        help="Seconds without a new transcript entry before an open worker turn counts as hung (default: 600).",
    )

    # --- tick ---
    tick_parser = subparsers.add_parser(
        "tick",
        help="Run one guarded Timbre tick (read, detect, dispatch, persist).",
    )
    tick_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the TickReport payload as JSON.",
    )
    tick_parser.add_argument(
        "--state-dir",
        default=None,
        help="Directory for timbre.lock, state.json, silence.json, last_foto.json, events.jsonl.",
    )
    tick_parser.add_argument(
        "--machine",
        default=None,
        help="Override machine name.",
    )
    tick_parser.add_argument(
        "--only-project",
        action="append",
        dest="only_projects",
        default=None,
        help="Restrict dispatch to specified project ID (repeatable).",
    )
    tick_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate detections and guard checks without sending or mutating state.",
    )
    tick_parser.add_argument(
        "--idle-seconds",
        type=int,
        default=120,
        help="Threshold in seconds before an idle worker emits F1_worker_idle (default: 120).",
    )
    tick_parser.add_argument(
        "--stall-seconds",
        type=int,
        default=600,
        help="Seconds without a new transcript entry before an open worker turn emits F6_worker_hung (default: 600).",
    )
    tick_parser.add_argument(
        "--ssh-host",
        default="goncloud",
        help="SSH host alias used for Telegram delivery (default: goncloud).",
    )

    # --- silence ---
    silence_parser = subparsers.add_parser(
        "silence",
        help="Manage silenced projects in silence.json.",
    )
    silence_parser.add_argument("--state-dir", default=None, help="Override state directory.")
    silence_parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")
    silence_sub = silence_parser.add_subparsers(dest="silence_cmd", required=True)

    silence_ls = silence_sub.add_parser("ls", help="List silenced projects.")
    silence_ls.add_argument("--state-dir", default=argparse.SUPPRESS, help="Override state directory.")
    silence_ls.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS, help="Emit JSON."
    )

    silence_add = silence_sub.add_parser("add", help="Silence a project.")
    silence_add.add_argument("project_id", help="Project ID to silence.")
    silence_add.add_argument("--reason", default="manual", help="Silence reason (default: manual).")
    silence_add.add_argument("--state-dir", default=argparse.SUPPRESS, help="Override state directory.")
    silence_add.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS, help="Emit JSON."
    )

    silence_rm = silence_sub.add_parser("rm", help="Unsilence a project.")
    silence_rm.add_argument("project_id", help="Project ID to unsilence.")
    silence_rm.add_argument("--state-dir", default=argparse.SUPPRESS, help="Override state directory.")
    silence_rm.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS, help="Emit JSON."
    )

    # --- state ---
    state_parser = subparsers.add_parser(
        "state",
        help="Export the persistent state in the v1 shape the previous code reads.",
    )
    state_parser.add_argument("--state-dir", default=None, help="Override state directory.")
    state_parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")
    state_sub = state_parser.add_subparsers(dest="state_cmd", required=True)
    state_export = state_sub.add_parser(
        "export-v1",
        help="Write state.json v1 and last_foto.json for a clean rollback.",
    )
    state_export.add_argument("--state-dir", default=argparse.SUPPRESS, help="Override state directory.")
    state_export.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS, help="Emit JSON."
    )

    # --- autostart ---
    autostart_parser = subparsers.add_parser(
        "autostart",
        help="Render, install, or uninstall zero-admin autostart definitions.",
    )
    autostart_parser.add_argument(
        "--platform",
        choices=("darwin", "win32"),
        default=None,
        help="Target platform (default: current platform).",
    )
    autostart_parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview changes without writing files or invoking system schedulers.",
    )
    autostart_parser.add_argument("--state-dir", default=None, help="Override state directory.")
    autostart_parser.add_argument("--repo-dir", default=None, help="Override repository directory.")
    autostart_parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")
    autostart_sub = autostart_parser.add_subparsers(dest="autostart_cmd", required=True)

    for action_name, help_text in (
        ("render", "Render the LaunchAgent plist or Windows schtasks command."),
        ("install", "Install the LaunchAgent or Windows scheduled task."),
        ("uninstall", "Remove the LaunchAgent or Windows scheduled task."),
    ):
        sp = autostart_sub.add_parser(action_name, help=help_text)
        sp.add_argument(
            "--platform",
            choices=("darwin", "win32"),
            default=argparse.SUPPRESS,
            help="Target platform (default: current platform).",
        )
        sp.add_argument(
            "--dry-run",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Preview without modifying the host.",
        )
        sp.add_argument("--state-dir", default=argparse.SUPPRESS, help="Override state directory.")
        sp.add_argument("--repo-dir", default=argparse.SUPPRESS, help="Override repository directory.")
        sp.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            default=argparse.SUPPRESS,
            help="Emit JSON.",
        )

    # --- rules ---
    rules_parser = subparsers.add_parser(
        "rules",
        help="Show, check, or safely sync versioned Timbre rules with AO projects.",
    )
    rules_parser.add_argument(
        "--rules-dir",
        default=None,
        help="Override directory containing orchestrator.md and worker.md.",
    )
    rules_parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")
    rules_sub = rules_parser.add_subparsers(dest="rules_cmd", required=True)

    rules_show = rules_sub.add_parser("show", help="Show the versioned orchestrator and worker rules.")
    rules_show.add_argument(
        "--rules-dir",
        default=argparse.SUPPRESS,
        help="Override directory containing orchestrator.md and worker.md.",
    )
    rules_show.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS, help="Emit JSON."
    )

    rules_check = rules_sub.add_parser(
        "check",
        help="Check whether an AO project's rules match the versioned Timbre rules.",
    )
    rules_check.add_argument("project_id", help="AO project ID.")
    rules_check.add_argument(
        "--rules-dir",
        default=argparse.SUPPRESS,
        help="Override directory containing orchestrator.md and worker.md.",
    )
    rules_check.add_argument(
        "--replace",
        action="store_true",
        default=False,
        help="Compare against replacing the entire rules text instead of preserving project notes.",
    )
    rules_check.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS, help="Emit JSON."
    )

    rules_sync = rules_sub.add_parser(
        "sync",
        help="Safely sync versioned Timbre rules into an AO project using field flags only.",
    )
    rules_sync.add_argument("project_id", help="AO project ID.")
    rules_sync.add_argument(
        "--rules-dir",
        default=argparse.SUPPRESS,
        help="Override directory containing orchestrator.md and worker.md.",
    )
    rules_sync.add_argument(
        "--replace",
        action="store_true",
        default=False,
        help="Replace the entire rules text instead of preserving project notes.",
    )
    rules_sync.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview the exact set-config argv without applying changes.",
    )
    rules_sync.add_argument(
        "--notify-live",
        action="store_true",
        default=False,
        help="Tell live coordinators to reread their rules even if AO was already in sync.",
    )
    rules_sync.add_argument(
        "--state-dir",
        default=None,
        help="Directory where reglas/<project>-coordinador.md is written for live coordinators.",
    )
    rules_sync.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS, help="Emit JSON."
    )

    return parser


def _format_human(foto: Foto) -> str:
    live_sessions = [s for s in foto.sessions if not s.is_terminated]
    lines: list[str] = [
        f"machine={foto.machine} ao={foto.ao_version} captured_at={format_utc_timestamp(foto.captured_at)}",
        (
            f"projects={len(foto.projects)} sessions={len(foto.sessions)} "
            f"(live={len(live_sessions)}) reviews={len(foto.reviews)} "
            f"open_prs={len(foto.open_prs)} gh_errors={len(foto.gh_errors)}"
        ),
    ]

    if foto.projects:
        lines.append("")
        lines.append("PROJECTS")
        for project in foto.projects:
            repo = project.github_repo or "(local)"
            lines.append(f"  {project.id}  {repo}")

    if foto.sessions:
        lines.append("")
        lines.append("SESSIONS")
        for session in foto.sessions:
            prs = ",".join(f"#{n}" for n in session.pr_numbers) or "-"
            term = "terminated" if session.is_terminated else "live"
            lines.append(
                f"  {session.id}  {session.role:<12}  {session.activity:<6}  "
                f"{session.status:<10}  {term:<10}  prs={prs}"
            )

    if foto.reviews:
        lines.append("")
        lines.append("REVIEWS")
        for review in foto.reviews:
            verdict = review.verdict or "-"
            lines.append(
                f"  {review.session_id}  PR #{review.pr_number}  "
                f"{review.status}  verdict={verdict}  sha={review.target_sha[:8]}"
            )

    if foto.open_prs:
        lines.append("")
        lines.append("OPEN PRS")
        for pr in foto.open_prs:
            lines.append(
                f"  {pr.project_id}  PR #{pr.number}  {pr.state}  "
                f"ci={pr.ci_state}  sha={pr.head_sha[:8]}"
            )

    if foto.gh_errors:
        lines.append("")
        lines.append("GH ERRORS")
        for err in foto.gh_errors:
            lines.append(f"  ! {err}")

    if foto.gaps:
        lines.append("")
        lines.append("GAPS")
        for gap in foto.gaps:
            where = ",".join(gap.project_ids) or "-"
            lines.append(
                f"  ! {gap.scope.value}  {where}  session={gap.session_id or '-'}  "
                f"{gap.fault}  {gap.command}: {gap.detail}"
            )

    return "\n".join(lines)


def _format_detect_human(foto: Foto, hechos: tuple[Hecho, ...]) -> str:
    lines: list[str] = [
        (
            f"machine={foto.machine} ao={foto.ao_version} "
            f"captured_at={format_utc_timestamp(foto.captured_at)} hechos={len(hechos)}"
        )
    ]
    if not hechos:
        lines.append("  (none)")
        return "\n".join(lines)

    for hecho in hechos:
        orch = hecho.orchestrator_id or "-"
        lines.append(
            f"  [{hecho.kind}] target={hecho.target} project={hecho.project_id} "
            f"orch={orch} key={hecho.fact_key} :: {hecho.summary}"
        )
    return "\n".join(lines)


def _plan_payload(plan: Plan) -> dict[str, Any]:
    """The plan as `timbre detect --state-dir` shows it, in the order the tick delivers it."""
    notices: list[dict[str, Any]] = []
    for item in plan.notices:
        if isinstance(item, DavidAlert):
            notices.append(
                {
                    "project_id": item.project_id,
                    "kind": item.kind,
                    "fact_key": item.fact_key,
                    "client_message_id": None,
                    "text": item.text,
                }
            )
        else:
            notices.append(
                {
                    "project_id": item.notice.project_id,
                    "kind": item.notice.kind_label,
                    "fact_key": item.notice.fact_key,
                    "client_message_id": (
                        item.recovery_cid
                        if item.recovery_cid is not None
                        else fact_client_message_id(item.notice.fact_key)
                    ),
                    "text": format_notice_message(item.notice),
                }
            )
    return {
        "hechos_count": plan.hechos_count,
        "remigrated": (
            None
            if plan.remigrated is None
            else {
                "fact_key": plan.remigrated.fact_key,
                "kind": "remigrated_v1",
                "text": plan.remigrated.text,
            }
        ),
        "drift": [
            {
                "project_id": gap.alert.project_id if gap.alert else None,
                "kind": gap.alert.kind if gap.alert else "contract",
                "fact_key": gap.alert.fact_key if gap.alert else gap.fields.get("drift_key"),
                "text": gap.alert.text if gap.alert else None,
            }
            for gap in plan.drift
        ],
        "unreadable": [
            {
                "project_id": note.project_id,
                "kind": "project_unreadable",
                "fact_key": note.alert.fact_key if note.alert else None,
                "suppressed": note.suppressed,
                "text": note.alert.text if note.alert else None,
            }
            for note in plan.unreadable
        ],
        "nonstandard": [
            {
                "project_id": note.project_id,
                "session_id": note.session_id,
                "kind": f"{note.activity}_activity",
                "fact_key": note.alert.fact_key if note.alert else None,
                "suppressed": note.suppressed,
                "text": note.alert.text if note.alert else None,
            }
            for note in plan.nonstandard
        ],
        "quota_notices": [
            {
                "project_id": notice.project_id,
                "kind": "quota_wait",
                "fact_key": notice.fact_key,
                "client_message_id": None,
                "text": notice.text,
            }
            for notice in plan.quota.notices
        ],
        "notices": notices,
        "held": [
            {
                "project_id": item.hecho.project_id,
                "kind": item.hecho.kind,
                "fact_key": item.hecho.fact_key,
                "reason": item.reason.value,
            }
            for item in plan.held
        ],
        "held_ci": [list(edge) for edge in sorted(plan.held_ci)],
        "ci_holds": [[list(edge), reason.value] for edge, reason in plan.ci_holds],
        "blocked": sorted(plan.quota.blocked),
        "wake": [
            {
                "project_id": event.project_id,
                "outcome": event.outcome,
                "fact_key": event.fact_key,
            }
            for event in plan.wake
        ],
    }


def _format_plan_human(plan: Plan, payload: Mapping[str, Any]) -> str:
    lines: list[str] = [
        (
            f"machine={plan.view.foto.machine} ao={plan.view.foto.ao_version} "
            f"hechos={plan.hechos_count} notices={len(payload['notices'])} "
            f"held={len(payload['held'])}"
        )
    ]
    for item in payload["notices"]:
        lines.append(
            f"  [{item['kind']}] target=orchestrator project={item['project_id']} "
            f"cid={item['client_message_id'] or '-'} key={item['fact_key']}"
        )
    for item in payload["quota_notices"]:
        lines.append(
            f"  [quota_wait] target=david project={item['project_id']} key={item['fact_key']}"
        )
    for item in payload["held"]:
        lines.append(
            f"  [HOLD {item['reason']}] project={item['project_id']} kind={item['kind']} "
            f"key={item['fact_key']}"
        )
    if not payload["notices"] and not payload["quota_notices"] and not payload["held"]:
        lines.append("  (none)")
    return "\n".join(lines)


def _emit_plan(
    args: argparse.Namespace,
    foto: Foto,
    runner: CommandRunner | None,
    ao_bin: str | None,
    out: TextIO,
) -> int:
    """`timbre detect --state-dir`: decide over the stored state, write nothing."""
    state_dir = Path(args.state_dir)
    try:
        ledger = Ledger.load(state_dir / "state.json")
        silence = SilenceStore.load(state_dir / "silence.json")
    except StateCorruptionError as exc:
        return _emit_state_error(exc, as_json=args.as_json, out=out)
    ledger.prune(foto.captured_at)
    client = AoClient(
        runner,
        ao_bin if ao_bin is not None else (resolve_ao_binary() or "ao"),
        AO_READ_TIMEOUT_SECONDS,
    )
    plan = decide(
        foto,
        ledger,
        silence,
        TickConfig(
            detector=DetectorConfig(
                worker_idle_seconds=args.idle_seconds,
                worker_stall_seconds=args.stall_seconds,
            )
        ),
        default_provider=client.default_provider,
    )
    payload = _plan_payload(plan)
    if args.as_json:
        _write_json(
            out,
            {
                "captured_at": format_utc_timestamp(foto.captured_at),
                "machine": foto.machine,
                "ao_version": foto.ao_version,
                "plan": payload,
            },
            indent=2,
        )
    else:
        out.write(_format_plan_human(plan, payload))
        out.write("\n")
    return EXIT_OK


def _format_tick_human(report: TickReport) -> str:
    lines = [
        (
            f"status={report.status} machine={report.machine} "
            f"ao={report.ao_version or '-'} commit={report.code_commit or '-'} "
            f"hechos={report.hechos_count} "
            f"actions={len(report.actions)}"
        )
    ]
    for action in report.actions:
        event = action.get("event", "unknown")
        pid = action.get("project_id") or "-"
        fk = action.get("fact_key") or "-"
        lines.append(f"  [{event}] project={pid} key={fk}")
    return "\n".join(lines)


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


def _handle_silence(args: argparse.Namespace, out: TextIO) -> int:
    state_dir = Path(args.state_dir) if args.state_dir is not None else default_state_dir()
    silence_path = state_dir / "silence.json"
    lock_path = state_dir / "timbre.lock"

    if args.silence_cmd == "ls":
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

    if args.silence_cmd == "add":
        with PidLock(lock_path) as lock:
            if not lock.acquired:
                return _emit_silence_busy(args, state_dir, out)
            try:
                store = SilenceStore.load(silence_path)
            except StateCorruptionError as exc:
                return _emit_state_error(exc, as_json=args.as_json, out=out)
            now_dt = datetime.now(timezone.utc)
            store.add(args.project_id, args.reason, now_dt)
            store.save(silence_path)
            entry = store.entries[args.project_id]
        if args.as_json:
            _write_json(
                out,
                {"action": "added", "project_id": args.project_id, "entry": entry},
                indent=2,
            )
        else:
            out.write(
                f"silenced {args.project_id} (reason={entry['reason']}, since={entry['since']})\n"
            )
        return EXIT_OK

    if args.silence_cmd == "rm":
        with PidLock(lock_path) as lock:
            if not lock.acquired:
                return _emit_silence_busy(args, state_dir, out)
            try:
                store = SilenceStore.load(silence_path)
                removed = store.remove(args.project_id)
                if removed:
                    state_path = state_dir / "state.json"
                    ledger: Ledger | None = None
                    if state_path.is_file():
                        ledger = Ledger.load(state_path)
                        ledger.attention.reset(args.project_id)
                    store.save(silence_path)
                    if ledger is not None:
                        ledger.save(state_path)
            except StateCorruptionError as exc:
                return _emit_state_error(exc, as_json=args.as_json, out=out)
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

    return 1


def _handle_state(args: argparse.Namespace, out: TextIO) -> int:
    state_dir = Path(args.state_dir) if args.state_dir is not None else default_state_dir()
    if args.state_cmd != "export-v1":
        return 1
    state_path = state_dir / "state.json"
    last_foto_path = state_dir / "last_foto.json"
    lock_path = state_dir / "timbre.lock"
    with PidLock(lock_path) as lock:
        if not lock.acquired:
            if args.as_json:
                _write_json(
                    out,
                    {
                        "status": "busy",
                        "detail": "timbre lock is held by an active tick; retry once it finishes",
                    },
                    indent=2,
                )
            else:
                out.write(
                    f"busy: timbre lock is held for {state_dir}; retry once the active tick finishes\n"
                )
            return 1
        try:
            ledger = Ledger.load(state_path)
        except StateCorruptionError as exc:
            return _emit_state_error(exc, as_json=args.as_json, out=out)
        state_v1, foto = ledger.export_v1()
        state_dir.mkdir(parents=True, exist_ok=True)
        # `last_foto.json` goes first: a failure there leaves `state.json` v2 with its
        # baseline, so a retry exports again and loses nothing. The other order would
        # leave a v1 file without a baseline and no `last_foto.json`, and the retry
        # would read that v1 and drop `sessions` and `pr_ci` for good.
        if foto is not None:
            atomic_write_json(last_foto_path, foto)
        atomic_write_json(state_path, state_v1)
    if args.as_json:
        _write_json(
            out,
            {
                "status": "ok",
                "version": 1,
                "state": str(state_path),
                "last_foto": str(last_foto_path) if foto is not None else None,
            },
            indent=2,
        )
    else:
        suffix = f" and {last_foto_path}" if foto is not None else ""
        out.write(f"exported v1 state to {state_path}{suffix}\n")
    return EXIT_OK


def _handle_autostart(
    args: argparse.Namespace,
    *,
    runner: CommandRunner,
    out: TextIO,
) -> int:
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
            runner=runner,
        )
    elif args.autostart_cmd == "uninstall":
        res = uninstall_autostart(
            platform=target_platform,
            home_dir=home_dir,
            dry_run=args.dry_run,
            runner=runner,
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


def _format_rules_check_human(result: RulesCheckResult) -> str:
    return (
        f"project={result.project_id} in_sync={str(result.in_sync).lower()} "
        f"orchestrator={result.orchestrator_hash}->{result.expected_orchestrator_hash} "
        f"({'ok' if result.orchestrator_in_sync else 'drift'}) "
        f"agent={result.agent_hash}->{result.expected_agent_hash} "
        f"({'ok' if result.agent_in_sync else 'drift'})"
    )


def _format_rules_sync_human(result: RulesSyncResult) -> str:
    lines = [
        (
            f"project={result.project_id} changed={str(result.changed).lower()} "
            f"dry_run={str(result.dry_run).lower()} "
            f"orchestrator_updated={str(result.orchestrator_updated).lower()} "
            f"agent_updated={str(result.agent_updated).lower()}"
        )
    ]
    if result.argv:
        lines.append(f"argv={format_cmdline(list(result.argv))}")
    if result.rules_path is not None:
        lines.append(f"rules_path={result.rules_path}")
    if result.notified_sessions:
        lines.append(f"notified={','.join(result.notified_sessions)}")
    lines.extend(f"notify_error={error}" for error in result.notify_errors)
    return "\n".join(lines)


def _handle_rules(
    args: argparse.Namespace,
    *,
    runner: CommandRunner,
    ao_bin: str | None,
    out: TextIO,
) -> int:
    rules_dir = Path(args.rules_dir) if args.rules_dir is not None else None

    if args.rules_cmd == "show":
        try:
            bundle = load_rules_bundle(rules_dir)
        except (OSError, ValueError) as exc:
            _write_json(out, {"status": "rules_error", "detail": str(exc)})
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

    if args.rules_cmd == "check":
        try:
            outcome = check_project_rules(
                args.project_id,
                rules_dir=rules_dir,
                replace_all=args.replace,
                runner=runner,
                ao_bin=ao_bin,
            )
        except (OSError, ValueError) as exc:
            _write_json(out, {"status": "rules_error", "detail": str(exc)})
            return 1

        if isinstance(outcome, (DaemonOffline, CliContractError)):
            return _emit_read_error(outcome, out)

        if args.as_json:
            _write_json(out, outcome.to_dict(), indent=2)
        else:
            out.write(_format_rules_check_human(outcome))
            out.write("\n")
        return EXIT_OK if outcome.in_sync else EXIT_RULES_OUT_OF_SYNC

    if args.rules_cmd == "sync":
        try:
            outcome = sync_project_rules(
                args.project_id,
                rules_dir=rules_dir,
                replace_all=args.replace,
                dry_run=args.dry_run,
                notify_live=args.notify_live,
                state_dir=Path(args.state_dir) if args.state_dir is not None else None,
                runner=runner,
                ao_bin=ao_bin,
            )
        except (OSError, ValueError) as exc:
            _write_json(out, {"status": "rules_error", "detail": str(exc)})
            return 1

        if isinstance(outcome, (DaemonOffline, CliContractError)):
            return _emit_read_error(outcome, out)

        if args.as_json:
            _write_json(out, outcome.to_dict(), indent=2)
        else:
            out.write(_format_rules_sync_human(outcome))
            out.write("\n")
        return EXIT_OK

    return 1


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


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner | None = None,
    notifier: Notifier | None = None,
    ao_bin: str | None = None,
    gh_bin: str | None = None,
    stdout: TextIO | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    out = _prepare_output_stream(stdout)

    if args.command == "read":
        outcome = read_foto(
            machine=args.machine,
            runner=runner,
            ao_bin=ao_bin,
            gh_bin=gh_bin,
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

    if args.command == "detect":
        prev_foto: Foto | None = None
        if args.prev_foto is not None:
            try:
                prev_foto = _load_foto_file(args.prev_foto)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                _write_json(
                    out,
                    {"status": "input_error", "path": args.prev_foto, "detail": str(exc)},
                )
                return 1

        if args.foto is not None:
            try:
                curr_foto = _load_foto_file(args.foto)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                _write_json(
                    out,
                    {"status": "input_error", "path": args.foto, "detail": str(exc)},
                )
                return 1
        else:
            outcome = read_foto(
                machine=args.machine,
                runner=runner,
                ao_bin=ao_bin,
                gh_bin=gh_bin,
                repo_cache_path=args.cache_path,
            )
            if not isinstance(outcome, FotoOk):
                return _emit_read_error(outcome, out)
            curr_foto = outcome.foto

        if args.state_dir is not None:
            return _emit_plan(args, curr_foto, runner, ao_bin, out)
        hechos = detect(
            curr_foto,
            baseline=Baseline.from_foto(prev_foto),
            config=DetectorConfig(
                worker_idle_seconds=args.idle_seconds,
                worker_stall_seconds=args.stall_seconds,
            ),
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

    if args.command == "tick":
        state_dir = Path(args.state_dir) if args.state_dir is not None else default_state_dir()
        only_projects = frozenset(args.only_projects) if args.only_projects else None
        active_notifier = (
            notifier
            if notifier is not None
            else make_ssh_telegram_notifier(ssh_host=args.ssh_host)
        )
        report = run_tick(
            state_dir=state_dir,
            machine=args.machine,
            runner=runner,
            notifier=active_notifier,
            ao_bin=ao_bin,
            gh_bin=gh_bin,
            config=TickConfig(
                detector=DetectorConfig(
                    worker_idle_seconds=args.idle_seconds,
                    worker_stall_seconds=args.stall_seconds,
                ),
                only_projects=only_projects,
                dry_run=args.dry_run,
            ),
        )
        if args.as_json:
            _write_json(out, report.to_dict(), indent=2)
        elif report.status != "daemon_offline":
            out.write(_format_tick_human(report))
            out.write("\n")

        if report.status == "cli_contract_error":
            return EXIT_CLI_CONTRACT_ERROR
        if report.status == "state_error":
            return EXIT_STATE_ERROR
        return EXIT_OK

    if args.command == "silence":
        return _handle_silence(args, out)

    if args.command == "state":
        return _handle_state(args, out)

    if args.command == "autostart":
        return _handle_autostart(args, runner=runner, out=out)

    if args.command == "rules":
        return _handle_rules(args, runner=runner, ao_bin=ao_bin, out=out)

    return 1
