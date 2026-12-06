"""Cases shared by the codec characterization files.

The fixed timestamps, the fixture builders and the base ``ModelCase`` live here so
the per-dataclass cases and the aggregate ones read the same values without importing
each other.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
import unittest

from timbre.models import (
    Foto,
    GapScope,
    Hecho,
    PendingReport,
    PrSnapshot,
    ProgressSnapshot,
    ProjectInfo,
    ReadGap,
    ReviewSnapshot,
    SessionSnapshot,
    TurnSnapshot,
)


T0 = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 11, 20, 12, 1, 2, 345678, tzinfo=timezone.utc)
T2 = datetime(2026, 11, 20, 12, 2, 3, tzinfo=timezone.utc)
T3 = datetime(2026, 11, 20, 12, 3, 4, tzinfo=timezone.utc)


def project() -> ProjectInfo:
    return ProjectInfo(id="proj-1", github_repo="owner/repo")


def turn(entry: str = "turn-1", state: str = "completed") -> TurnSnapshot:
    return TurnSnapshot(
        id=entry,
        state=state,
        started_at=T0,
        completed_at=T1,
        error="boom" if state == "failed" else None,
    )


def progress() -> ProgressSnapshot:
    return ProgressSnapshot(last_entry_at=T1, last_step="step-7", turn_id="turn-1")


def report() -> PendingReport:
    return PendingReport(
        id="report-1",
        session_id="sess-1",
        project_id="proj-1",
        state="pending",
        created_at=T2,
    )


def session() -> SessionSnapshot:
    return SessionSnapshot(
        id="sess-1",
        project_id="proj-1",
        role="worker",
        status="running",
        activity="active",
        is_terminated=False,
        last_activity_at=T0,
        updated_at=T1,
        pr_numbers=(12, 34),
        last_turn=turn("turn-1"),
        activity_detail="tool_call",
        progress=progress(),
        open_turn=turn("turn-2", "running"),
        failed_turns=(turn("turn-0", "failed"),),
        progress_readable=False,
        progress_covers_turn=True,
        completed_turns=(turn("turn-1"),),
    )


def review() -> ReviewSnapshot:
    return ReviewSnapshot(
        session_id="sess-1",
        project_id="proj-1",
        pr_number=12,
        target_sha="cafebabe",
        run_id="run-9",
        status="complete",
        verdict="approve",
        created_at=T3,
    )


def pull_request() -> PrSnapshot:
    return PrSnapshot(
        project_id="proj-1",
        number=34,
        state="open",
        head_sha="deadbeef",
        ci_state="passing",
        updated_at=T2,
    )


def gap() -> ReadGap:
    return ReadGap(
        scope=GapScope.PROJECT,
        command="ao session get {id}",
        fault="timeout",
        detail="no answer",
        project_ids=("proj-1",),
        session_id="sess-1",
    )


def foto() -> Foto:
    return Foto(
        schema_version=1,
        machine="gon-pc",
        ao_version="0.15.7",
        captured_at=T3,
        projects=(project(),),
        sessions=(session(),),
        reviews=(review(),),
        open_prs=(pull_request(),),
        gh_errors=("rate limited",),
        failed_gh_repos=("owner/repo",),
        pending_reports=(report(),),
        reports_error="database locked",
        gaps=(gap(),),
    )


def hecho() -> Hecho:
    return Hecho(
        kind="F2_ci_done",
        project_id="proj-1",
        target="orchestrator",
        orchestrator_id="orch-1",
        fact_key="f2b:proj-1:34:cafebabe:passing",
        detected_at=T0,
        summary="CI passing on PR #34",
        session_id="sess-1",
        event_at=T1,
        pr_number=34,
    )


class ModelCase(unittest.TestCase):
    """Small helpers shared by the per-dataclass cases."""

    def round_trip(self, obj: object) -> None:
        dumped = obj.to_dict()  # type: ignore[attr-defined]
        self.assertEqual(type(obj).from_dict(dumped), obj)  # type: ignore[attr-defined]
        json.dumps(dumped)

    def ignores_unknown(self, obj: object) -> None:
        payload = dict(obj.to_dict())  # type: ignore[attr-defined]
        payload["zzz_unknown"] = {"not": "a field"}
        self.assertEqual(type(obj).from_dict(payload), obj)  # type: ignore[attr-defined]

    def rejects(
        self,
        exception: type[BaseException],
        message: str,
        call: object,
    ) -> None:
        with self.assertRaises(exception) as caught:  # type: ignore[arg-type]
            call()  # type: ignore[operator]
        self.assertEqual(str(caught.exception), message)
