"""Command-line interface for goncloud-timbre."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import sys
from typing import TextIO

from timbre.lector import CommandRunner, read_foto, run_subprocess
from timbre.models import (
    CliContractError,
    DaemonOffline,
    Foto,
    FotoOk,
    format_utc_timestamp,
)

EXIT_OK = 0
EXIT_DAEMON_OFFLINE = 2
EXIT_CLI_CONTRACT_ERROR = 3


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="timbre",
        description="Read-only observer for Agent Orchestrator and GitHub PR state.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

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

    return "\n".join(lines)


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner = run_subprocess,
    ao_bin: str | None = None,
    gh_bin: str | None = None,
    stdout: TextIO | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    out = sys.stdout if stdout is None else stdout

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
                out.write(json.dumps(outcome.foto.to_dict(), indent=2, ensure_ascii=False))
                out.write("\n")
            else:
                out.write(_format_human(outcome.foto))
                out.write("\n")
            return EXIT_OK

        if isinstance(outcome, DaemonOffline):
            out.write(
                json.dumps(
                    {"status": "daemon_offline", "reason": outcome.reason},
                    ensure_ascii=False,
                )
            )
            out.write("\n")
            return EXIT_DAEMON_OFFLINE

        if isinstance(outcome, CliContractError):
            out.write(
                json.dumps(
                    {
                        "status": "cli_contract_error",
                        "ao_version": outcome.ao_version,
                        "command": outcome.command,
                        "detail": outcome.detail,
                    },
                    ensure_ascii=False,
                )
            )
            out.write("\n")
            return EXIT_CLI_CONTRACT_ERROR

    return 1
