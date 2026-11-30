"""The human views of what Timbre reads, detects and would deliver."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from timbre.guard import format_cmdline
from timbre.models import Foto, Hecho, format_utc_timestamp
from timbre.rules import RulesCheckResult, RulesSyncResult
from timbre.tick import TickReport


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


def _action_target(event: str) -> str:
    """Who an announced action would reach, as the human view labels it."""
    if event in ("dry_run_ao_send", "dry_run_recover_only"):
        return "orchestrator"
    if event in (
        "dry_run_notify_david",
        "dry_run_quota_notify_david",
        "dry_run_escalated_unresponsive",
    ):
        return "david"
    return "-"


def _format_plan_human(
    machine: str, ao_version: str | None, hechos_count: int, actions: Sequence[Mapping[str, Any]]
) -> str:
    """The actions a dry-run tick would take, one line each."""
    lines: list[str] = [
        (
            f"machine={machine} ao={ao_version or '-'} "
            f"hechos={hechos_count} actions={len(actions)}"
        )
    ]
    for action in actions:
        event = str(action.get("event", "unknown"))
        lines.append(
            f"  [{event}] target={_action_target(event)} "
            f"project={action.get('project_id') or '-'} "
            f"cid={action.get('client_message_id') or '-'} "
            f"key={action.get('fact_key') or '-'}"
        )
    if not actions:
        lines.append("  (none)")
    return "\n".join(lines)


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
