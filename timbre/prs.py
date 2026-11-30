"""Open PRs from GitHub: the CI rollup, the snapshots, and which project owns each."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from timbre.models import (
    CiState,
    PrSnapshot,
    ReviewSnapshot,
    SessionSnapshot,
    parse_utc_timestamp,
)

POST_CRASH_PR_GRACE_SECONDS = 86400.0

_FAILING_CONCLUSIONS: frozenset[str] = frozenset(
    {"failure", "error", "timed_out", "cancelled", "action_required", "startup_failure"}
)
_PENDING_STATUSES: frozenset[str] = frozenset(
    {"pending", "in_progress", "queued", "expected", "waiting", "requested"}
)
_PASSING_CONCLUSIONS: frozenset[str] = frozenset({"success", "neutral", "skipped"})


def reduce_ci_rollup(rollup: list[dict[str, Any]] | None) -> CiState:
    """Reduce GitHub statusCheckRollup (CheckRun + StatusContext) to a single CiState."""
    if not rollup:
        return "none"

    has_failing = False
    has_pending = False
    has_passing = False
    has_unknown = False

    for entry in rollup:
        if not isinstance(entry, Mapping):
            has_unknown = True
            continue

        typename = str(entry.get("__typename", "")).strip()
        is_status_context = typename == "StatusContext" or (
            "state" in entry and "status" not in entry and "conclusion" not in entry
        )

        if is_status_context:
            state = str(entry.get("state") or "").strip().lower()
            if state in _FAILING_CONCLUSIONS:
                has_failing = True
            elif state in _PENDING_STATUSES:
                has_pending = True
            elif state in _PASSING_CONCLUSIONS:
                has_passing = True
            else:
                has_unknown = True
            continue

        status = str(entry.get("status") or "").strip().lower()
        conclusion = str(entry.get("conclusion") or "").strip().lower()

        if status in _PENDING_STATUSES:
            has_pending = True
        elif conclusion in _FAILING_CONCLUSIONS:
            has_failing = True
        elif conclusion in _PENDING_STATUSES:
            has_pending = True
        elif conclusion in _PASSING_CONCLUSIONS:
            has_passing = True
        elif status == "completed" and not conclusion:
            has_unknown = True
        else:
            has_unknown = True

    if has_failing:
        return "failing"
    if has_pending:
        return "pending"
    if has_passing and not has_unknown:
        return "passing"
    if has_unknown:
        return "unknown"
    return "none"


@dataclass(frozen=True, slots=True)
class PrOwnership:
    """The session facts that decide which project(s) an open PR belongs to."""

    live_project_ids: set[str]
    active_worker_project_ids: set[str]
    terminated_orch_timestamps: dict[str, datetime]
    pr_owners: dict[int, set[str]]

    @classmethod
    def of(
        cls,
        sessions: Sequence[SessionSnapshot],
        reviews: Sequence[ReviewSnapshot],
    ) -> PrOwnership:
        live_project_ids = {s.project_id for s in sessions if not s.is_terminated}
        active_worker_project_ids = {
            s.project_id
            for s in sessions
            if s.role == "worker" and not s.is_terminated and s.status != "merged"
        }
        latest_term_orch_by_project: dict[str, datetime] = {}
        for session in sessions:
            if session.role == "orchestrator" and session.is_terminated:
                prev_ts = latest_term_orch_by_project.get(session.project_id)
                if prev_ts is None or session.updated_at > prev_ts:
                    latest_term_orch_by_project[session.project_id] = session.updated_at
        live_orch_projects = {
            s.project_id
            for s in sessions
            if s.role == "orchestrator" and not s.is_terminated
        }
        terminated_orch_timestamps = {
            pid: term_at
            for pid, term_at in latest_term_orch_by_project.items()
            if pid not in live_orch_projects
        }
        pr_owners: dict[int, set[str]] = {}
        for session in sessions:
            for pr_num in session.pr_numbers:
                pr_owners.setdefault(pr_num, set()).add(session.project_id)
        for review in reviews:
            pr_owners.setdefault(review.pr_number, set()).add(review.project_id)
        return cls(
            live_project_ids=live_project_ids,
            active_worker_project_ids=active_worker_project_ids,
            terminated_orch_timestamps=terminated_orch_timestamps,
            pr_owners=pr_owners,
        )


def _attribute_pr_projects(
    pr_number: int,
    pr_updated_at: datetime,
    candidate_project_ids: list[str],
    ownership: PrOwnership,
) -> list[str]:
    """Attribute an open PR to the right AO project(s) when multiple projects share a repo."""
    if len(candidate_project_ids) <= 1:
        return candidate_project_ids
    owners = ownership.pr_owners.get(pr_number)
    if owners:
        matched = [pid for pid in candidate_project_ids if pid in owners]
        if matched:
            return matched
    active_or_crashed = [
        pid
        for pid in candidate_project_ids
        if pid in ownership.active_worker_project_ids
        or (
            pid in ownership.terminated_orch_timestamps
            and (
                pr_updated_at - ownership.terminated_orch_timestamps[pid]
            ).total_seconds()
            <= POST_CRASH_PR_GRACE_SECONDS
        )
    ]
    if active_or_crashed:
        return active_or_crashed
    live = [pid for pid in candidate_project_ids if pid in ownership.live_project_ids]
    if live:
        return live
    return candidate_project_ids


def parse_gh_prs(
    payload: Any,
    project_ids: list[str],
    ownership: PrOwnership,
) -> list[PrSnapshot] | str:
    """One `gh pr list` answer as snapshots, or the reason it cannot be read."""
    if not isinstance(payload, list):
        return "gh pr list output is not a JSON array"

    snapshots: list[PrSnapshot] = []
    for item in payload:
        if not isinstance(item, dict):
            return "gh pr item is not an object"
        number = item.get("number")
        if isinstance(number, bool) or not isinstance(number, int):
            return "gh pr item missing integer 'number'"
        state = item.get("state")
        if not isinstance(state, str) or not state:
            return "gh pr item missing string 'state'"
        head_sha = item.get("headRefOid")
        if not isinstance(head_sha, str) or not head_sha:
            return "gh pr item missing string 'headRefOid'"
        updated_at_raw = item.get("updatedAt")
        if not isinstance(updated_at_raw, str):
            return "gh pr item missing string 'updatedAt'"
        try:
            updated_at = parse_utc_timestamp(updated_at_raw)
        except ValueError as exc:
            return f"gh pr item invalid 'updatedAt': {exc}"

        rollup = item.get("statusCheckRollup")
        if rollup is not None and not isinstance(rollup, list):
            return "gh pr item 'statusCheckRollup' must be a list or null"
        ci_state = reduce_ci_rollup(rollup)

        attributed = _attribute_pr_projects(number, updated_at, project_ids, ownership)
        for project_id in attributed:
            snapshots.append(
                PrSnapshot(
                    project_id=project_id,
                    number=number,
                    state=state,
                    head_sha=head_sha,
                    ci_state=ci_state,
                    updated_at=updated_at,
                )
            )
    return snapshots
