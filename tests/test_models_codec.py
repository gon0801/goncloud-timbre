"""Characterization of every ``to_dict`` / ``from_dict`` pair in ``timbre.models``.

Each frozen dataclass that crosses a JSON boundary is pinned here: the exact dict it
writes, the round trip with every field populated, the defaults a state written before
an optional field existed must keep, and every rejection it makes today (wrong type,
``bool`` where an ``int`` belongs, ``None`` where a value is required, an unknown
``Literal``/``Enum`` value, a malformed collection, and an unknown key it ignores).

The messages are asserted whole because they are the contract the tolerant loaders
depend on: each one names the field and the type it expected.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from timbre.models import (
    VALID_ACTIVITY_STATES,
    VALID_CI_STATES,
    VALID_FACT_KINDS,
    VALID_FACT_TARGETS,
    VALID_REVIEW_STATUSES,
    VALID_SESSION_ROLES,
    VALID_TURN_STATES,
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


class TestProjectInfo(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        self.assertEqual(
            project().to_dict(),
            {"id": "proj-1", "github_repo": "owner/repo"},
        )
        self.round_trip(project())

    def test_key_order(self) -> None:
        self.assertEqual(list(project().to_dict()), ["id", "github_repo"])

    def test_historical_default_when_repo_is_missing(self) -> None:
        self.assertEqual(
            ProjectInfo.from_dict({"id": "proj-1"}),
            ProjectInfo(id="proj-1", github_repo=None),
        )
        self.assertIsNone(ProjectInfo.from_dict({"id": "p", "github_repo": None}).github_repo)

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(project())

    def test_rejections(self) -> None:
        self.rejects(ValueError, "field 'id' must be str", lambda: ProjectInfo.from_dict({}))
        self.rejects(ValueError, "field 'id' must be str", lambda: ProjectInfo.from_dict({"id": 1}))
        self.rejects(
            ValueError,
            "field 'id' must be str",
            lambda: ProjectInfo.from_dict({"id": None}),
        )
        self.rejects(
            ValueError,
            "field 'github_repo' must be str or None",
            lambda: ProjectInfo.from_dict({"id": "p", "github_repo": 1}),
        )

    def test_a_non_mapping_payload_is_rejected(self) -> None:
        with self.assertRaises(AttributeError):
            ProjectInfo.from_dict(42)  # type: ignore[arg-type]


class TestTurnSnapshot(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        self.assertEqual(
            turn().to_dict(),
            {
                "id": "turn-1",
                "state": "completed",
                "started_at": "2026-11-20T12:00:00Z",
                "completed_at": "2026-11-20T12:01:02.345678Z",
                "error": None,
            },
        )
        self.round_trip(turn())

    def test_key_order(self) -> None:
        self.assertEqual(
            list(turn().to_dict()),
            ["id", "state", "started_at", "completed_at", "error"],
        )

    def test_every_turn_state_is_accepted(self) -> None:
        for state in VALID_TURN_STATES:
            payload = {**turn().to_dict(), "state": state}
            self.assertEqual(TurnSnapshot.from_dict(payload).state, state)

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(turn())

    def test_rejections(self) -> None:
        base = turn().to_dict()
        self.rejects(
            ValueError,
            "field 'state' has unexpected value 'zzz'",
            lambda: TurnSnapshot.from_dict({**base, "state": "zzz"}),
        )
        self.rejects(
            ValueError,
            "field 'state' must be str",
            lambda: TurnSnapshot.from_dict({**base, "state": 3}),
        )
        self.rejects(
            ValueError,
            "invalid RFC3339 timestamp: 'nope'",
            lambda: TurnSnapshot.from_dict({**base, "started_at": "nope"}),
        )
        self.rejects(
            ValueError,
            "field 'started_at' must be str",
            lambda: TurnSnapshot.from_dict({**base, "started_at": 3}),
        )
        self.rejects(
            ValueError,
            "field 'completed_at' must be str or None",
            lambda: TurnSnapshot.from_dict({**base, "completed_at": 3}),
        )
        self.rejects(
            ValueError,
            "field 'error' must be str or None",
            lambda: TurnSnapshot.from_dict({**base, "error": 3}),
        )
        for key in ("id", "state", "started_at"):
            payload = {k: v for k, v in base.items() if k != key}
            with self.assertRaises(ValueError):
                TurnSnapshot.from_dict(payload)

    def test_completed_at_and_error_are_optional(self) -> None:
        loaded = TurnSnapshot.from_dict(
            {
                "id": "turn-1",
                "state": "running",
                "started_at": "2026-11-20T12:00:00Z",
                "completed_at": None,
                "error": None,
            }
        )
        self.assertIsNone(loaded.completed_at)
        self.assertIsNone(loaded.error)


class TestProgressSnapshot(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        self.assertEqual(
            progress().to_dict(),
            {
                "last_entry_at": "2026-11-20T12:01:02.345678Z",
                "last_step": "step-7",
                "turn_id": "turn-1",
            },
        )
        self.round_trip(progress())

    def test_key_order(self) -> None:
        self.assertEqual(list(progress().to_dict()), ["last_entry_at", "last_step", "turn_id"])

    def test_historical_default_when_turn_id_is_missing(self) -> None:
        loaded = ProgressSnapshot.from_dict(
            {
                "last_entry_at": "2026-11-20T12:00:00Z",
                "last_step": "step-7",
            }
        )
        self.assertIsNone(loaded.turn_id)

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(progress())

    def test_rejections(self) -> None:
        base = progress().to_dict()
        self.rejects(
            ValueError,
            "field 'turn_id' must be str or None",
            lambda: ProgressSnapshot.from_dict({**base, "turn_id": 3}),
        )
        self.rejects(
            ValueError,
            "field 'last_step' must be str",
            lambda: ProgressSnapshot.from_dict({**base, "last_step": 3}),
        )
        self.rejects(
            ValueError,
            "field 'last_entry_at' must be str",
            lambda: ProgressSnapshot.from_dict({**base, "last_entry_at": 3}),
        )
        self.rejects(
            ValueError,
            "invalid RFC3339 timestamp: 'x'",
            lambda: ProgressSnapshot.from_dict({**base, "last_entry_at": "x"}),
        )


class TestPendingReport(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        self.assertEqual(
            report().to_dict(),
            {
                "id": "report-1",
                "session_id": "sess-1",
                "project_id": "proj-1",
                "state": "pending",
                "created_at": "2026-11-20T12:02:03Z",
            },
        )
        self.round_trip(report())

    def test_key_order(self) -> None:
        self.assertEqual(
            list(report().to_dict()),
            ["id", "session_id", "project_id", "state", "created_at"],
        )

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(report())

    def test_rejections(self) -> None:
        base = report().to_dict()
        for key in ("id", "session_id", "project_id", "state"):
            self.rejects(
                ValueError,
                f"field '{key}' must be str",
                lambda key=key: PendingReport.from_dict({**base, key: 3}),
            )
        self.rejects(
            ValueError,
            "invalid RFC3339 timestamp: 'x'",
            lambda: PendingReport.from_dict({**base, "created_at": "x"}),
        )
        for key in base:
            payload = {k: v for k, v in base.items() if k != key}
            with self.assertRaises(ValueError):
                PendingReport.from_dict(payload)


class TestSessionSnapshot(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        dumped = session().to_dict()
        self.assertEqual(
            dumped,
            {
                "id": "sess-1",
                "project_id": "proj-1",
                "role": "worker",
                "status": "running",
                "activity": "active",
                "is_terminated": False,
                "last_activity_at": "2026-11-20T12:00:00Z",
                "updated_at": "2026-11-20T12:01:02.345678Z",
                "pr_numbers": [12, 34],
                "last_turn": turn("turn-1").to_dict(),
                "activity_detail": "tool_call",
                "progress": progress().to_dict(),
                "open_turn": turn("turn-2", "running").to_dict(),
                "failed_turns": [turn("turn-0", "failed").to_dict()],
                "completed_turns": [turn("turn-1").to_dict()],
                "progress_readable": False,
                "progress_covers_turn": True,
                "last_turn_reply": "unknown", "last_turn_asked_at": None, "closure": None,
            },
        )
        self.assertIsInstance(dumped["pr_numbers"], list)
        self.assertIsInstance(dumped["failed_turns"], list)
        self.assertIsInstance(dumped["completed_turns"], list)
        self.round_trip(session())

    def test_key_order(self) -> None:
        self.assertEqual(
            list(session().to_dict()),
            [
                "id",
                "project_id",
                "role",
                "status",
                "activity",
                "is_terminated",
                "last_activity_at",
                "updated_at",
                "pr_numbers",
                "last_turn",
                "activity_detail",
                "progress",
                "open_turn",
                "failed_turns",
                "completed_turns",
                "progress_readable",
                "progress_covers_turn",
                "last_turn_reply", "last_turn_asked_at", "closure",
            ],
        )

    def test_every_role_and_activity_is_accepted(self) -> None:
        base = session().to_dict()
        for role in VALID_SESSION_ROLES:
            self.assertEqual(SessionSnapshot.from_dict({**base, "role": role}).role, role)
        for activity in VALID_ACTIVITY_STATES:
            self.assertEqual(
                SessionSnapshot.from_dict({**base, "activity": activity}).activity, activity
            )

    def test_historical_defaults_for_every_optional_field(self) -> None:
        base = session().to_dict()
        for key in ("last_turn", "activity_detail", "progress", "open_turn", "last_turn_asked_at", "closure"):
            loaded = SessionSnapshot.from_dict({k: v for k, v in base.items() if k != key})
            self.assertIsNone(getattr(loaded, key))
        for key in ("failed_turns", "completed_turns"):
            loaded = SessionSnapshot.from_dict({k: v for k, v in base.items() if k != key})
            self.assertEqual(getattr(loaded, key), ())
        for key in ("progress_readable", "progress_covers_turn"):
            loaded = SessionSnapshot.from_dict({k: v for k, v in base.items() if k != key})
            self.assertIs(getattr(loaded, key), True)

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(session())

    def test_rejections(self) -> None:
        base = session().to_dict()
        cases = (
            ("role", "boss", "field 'role' has unexpected value 'boss'"),
            ("role", 3, "field 'role' must be str"),
            ("activity", "zzz", "field 'activity' has unexpected value 'zzz'"),
            ("activity", 3, "field 'activity' must be str"),
            ("status", 3, "field 'status' must be str"),
            ("is_terminated", 1, "field 'is_terminated' must be bool"),
            ("pr_numbers", 3, "field 'pr_numbers' must be a list of ints"),
            ("pr_numbers", [True], "field 'pr_numbers' must be a list of ints"),
            ("pr_numbers", ["1"], "field 'pr_numbers' must be a list of ints"),
            ("last_turn", 3, "field 'last_turn' must be an object or null"),
            ("last_turn", [], "field 'last_turn' must be an object or null"),
            ("progress", 3, "field 'progress' must be an object or null"),
            ("open_turn", 3, "field 'open_turn' must be an object or null"),
            ("activity_detail", 3, "field 'activity_detail' must be str or null"),
            ("failed_turns", 3, "field 'failed_turns' must be a list"),
            ("completed_turns", 3, "field 'completed_turns' must be a list"),
            ("progress_readable", 1, "field 'progress_readable' must be bool"),
            ("progress_covers_turn", 0, "field 'progress_covers_turn' must be bool"),
            ("last_turn_reply", "maybe", "field 'last_turn_reply' has unexpected value 'maybe'"),
            ("last_activity_at", 3, "field 'last_activity_at' must be str"),
            ("updated_at", 3, "field 'updated_at' must be str"),
        )
        for key, value, message in cases:
            self.rejects(
                ValueError,
                message,
                lambda key=key, value=value: SessionSnapshot.from_dict({**base, key: value}),
            )
        self.rejects(
            ValueError,
            "invalid RFC3339 timestamp: 'x'",
            lambda: SessionSnapshot.from_dict({**base, "last_activity_at": "x"}),
        )
        for key in ("id", "project_id", "role", "status", "activity", "is_terminated",
                    "last_activity_at", "updated_at", "pr_numbers"):
            payload = {k: v for k, v in base.items() if k != key}
            with self.assertRaises(ValueError):
                SessionSnapshot.from_dict(payload)

    def test_a_collection_element_that_is_not_an_object_is_rejected(self) -> None:
        base = session().to_dict()
        for key in ("failed_turns", "completed_turns"):
            with self.assertRaises(AttributeError):
                SessionSnapshot.from_dict({**base, key: [3]})

    def test_a_nested_turn_with_a_bad_value_is_rejected(self) -> None:
        base = session().to_dict()
        bad = {**turn().to_dict(), "state": "zzz"}
        self.rejects(
            ValueError,
            "field 'state' has unexpected value 'zzz'",
            lambda: SessionSnapshot.from_dict({**base, "failed_turns": [bad]}),
        )
        self.rejects(
            ValueError,
            "field 'state' has unexpected value 'zzz'",
            lambda: SessionSnapshot.from_dict({**base, "last_turn": bad}),
        )


class TestReviewSnapshot(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        self.assertEqual(
            review().to_dict(),
            {
                "session_id": "sess-1",
                "project_id": "proj-1",
                "pr_number": 12,
                "target_sha": "cafebabe",
                "run_id": "run-9",
                "status": "complete",
                "verdict": "approve",
                "created_at": "2026-11-20T12:03:04Z",
            },
        )
        self.round_trip(review())

    def test_key_order(self) -> None:
        self.assertEqual(
            list(review().to_dict()),
            [
                "session_id",
                "project_id",
                "pr_number",
                "target_sha",
                "run_id",
                "status",
                "verdict",
                "created_at",
            ],
        )

    def test_every_review_status_is_accepted(self) -> None:
        base = review().to_dict()
        for status in VALID_REVIEW_STATUSES:
            self.assertEqual(ReviewSnapshot.from_dict({**base, "status": status}).status, status)

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(review())

    def test_rejections(self) -> None:
        base = review().to_dict()
        self.rejects(
            ValueError,
            "field 'pr_number' must be int",
            lambda: ReviewSnapshot.from_dict({**base, "pr_number": True}),
        )
        self.rejects(
            ValueError,
            "field 'pr_number' must be int",
            lambda: ReviewSnapshot.from_dict({**base, "pr_number": "12"}),
        )
        self.rejects(
            ValueError,
            "field 'status' has unexpected value 'completed'",
            lambda: ReviewSnapshot.from_dict({**base, "status": "completed"}),
        )
        self.rejects(
            ValueError,
            "field 'status' has unexpected value 'zzz'",
            lambda: ReviewSnapshot.from_dict({**base, "status": "zzz"}),
        )
        self.rejects(
            ValueError,
            "field 'verdict' must be str",
            lambda: ReviewSnapshot.from_dict({**base, "verdict": 3}),
        )
        self.rejects(
            ValueError,
            "invalid RFC3339 timestamp: 'x'",
            lambda: ReviewSnapshot.from_dict({**base, "created_at": "x"}),
        )
        for key in base:
            payload = {k: v for k, v in base.items() if k != key}
            with self.assertRaises(ValueError):
                ReviewSnapshot.from_dict(payload)


class TestPrSnapshot(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        self.assertEqual(
            pull_request().to_dict(),
            {
                "project_id": "proj-1",
                "number": 34,
                "state": "open",
                "head_sha": "deadbeef",
                "ci_state": "passing",
                "updated_at": "2026-11-20T12:02:03Z",
            },
        )
        self.round_trip(pull_request())

    def test_key_order(self) -> None:
        self.assertEqual(
            list(pull_request().to_dict()),
            ["project_id", "number", "state", "head_sha", "ci_state", "updated_at"],
        )

    def test_every_ci_state_is_accepted(self) -> None:
        base = pull_request().to_dict()
        for state in VALID_CI_STATES:
            self.assertEqual(PrSnapshot.from_dict({**base, "ci_state": state}).ci_state, state)

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(pull_request())

    def test_rejections(self) -> None:
        base = pull_request().to_dict()
        self.rejects(
            ValueError,
            "field 'number' must be int",
            lambda: PrSnapshot.from_dict({**base, "number": True}),
        )
        self.rejects(
            ValueError,
            "field 'ci_state' has unexpected value 'zzz'",
            lambda: PrSnapshot.from_dict({**base, "ci_state": "zzz"}),
        )
        self.rejects(
            ValueError,
            "field 'state' must be str",
            lambda: PrSnapshot.from_dict({**base, "state": 3}),
        )
        for key in base:
            payload = {k: v for k, v in base.items() if k != key}
            with self.assertRaises(ValueError):
                PrSnapshot.from_dict(payload)


class TestReadGap(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        self.assertEqual(
            gap().to_dict(),
            {
                "scope": "project",
                "command": "ao session get {id}",
                "fault": "timeout",
                "detail": "no answer",
                "project_ids": ["proj-1"],
                "session_id": "sess-1",
            },
        )
        self.round_trip(gap())

    def test_key_order(self) -> None:
        self.assertEqual(
            list(gap().to_dict()),
            ["scope", "command", "fault", "detail", "project_ids", "session_id"],
        )

    def test_every_scope_round_trips(self) -> None:
        for scope in GapScope:
            self.assertEqual(
                ReadGap.from_dict({**gap().to_dict(), "scope": scope.value}).scope, scope
            )

    def test_historical_defaults(self) -> None:
        base = gap().to_dict()
        loaded = ReadGap.from_dict({k: v for k, v in base.items() if k != "project_ids"})
        self.assertEqual(loaded.project_ids, ())
        loaded = ReadGap.from_dict({k: v for k, v in base.items() if k != "session_id"})
        self.assertIsNone(loaded.session_id)

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(gap())

    def test_rejections(self) -> None:
        base = gap().to_dict()
        self.rejects(
            ValueError,
            "'zzz' is not a valid GapScope",
            lambda: ReadGap.from_dict({**base, "scope": "zzz"}),
        )
        self.rejects(
            ValueError,
            "field 'scope' must be str",
            lambda: ReadGap.from_dict({**base, "scope": 3}),
        )
        self.rejects(
            ValueError,
            "field 'scope' must be str",
            lambda: ReadGap.from_dict({k: v for k, v in base.items() if k != "scope"}),
        )
        self.rejects(
            ValueError,
            "field 'project_ids' must be a list of strings",
            lambda: ReadGap.from_dict({**base, "project_ids": 3}),
        )
        self.rejects(
            ValueError,
            "field 'project_ids' must be a list of strings",
            lambda: ReadGap.from_dict({**base, "project_ids": [3]}),
        )
        self.rejects(
            ValueError,
            "field 'session_id' must be str or None",
            lambda: ReadGap.from_dict({**base, "session_id": 3}),
        )
        self.rejects(
            ValueError,
            "field 'detail' must be str",
            lambda: ReadGap.from_dict({**base, "detail": 3}),
        )
        for key in ("command", "fault", "detail"):
            payload = {k: v for k, v in base.items() if k != key}
            with self.assertRaises(ValueError):
                ReadGap.from_dict(payload)


class TestFoto(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        dumped = foto().to_dict()
        self.assertEqual(dumped["schema_version"], 1)
        self.assertEqual(dumped["projects"], [project().to_dict()])
        self.assertEqual(dumped["sessions"], [session().to_dict()])
        self.assertEqual(dumped["reviews"], [review().to_dict()])
        self.assertEqual(dumped["open_prs"], [pull_request().to_dict()])
        self.assertEqual(dumped["pending_reports"], [report().to_dict()])
        self.assertEqual(dumped["gaps"], [gap().to_dict()])
        self.assertEqual(dumped["gh_errors"], ["rate limited"])
        self.assertEqual(dumped["failed_gh_repos"], ["owner/repo"])
        self.assertEqual(dumped["reports_error"], "database locked")
        self.round_trip(foto())

    def test_key_order(self) -> None:
        self.assertEqual(
            list(foto().to_dict()),
            [
                "schema_version",
                "machine",
                "ao_version",
                "captured_at",
                "projects",
                "sessions",
                "reviews",
                "open_prs",
                "gh_errors",
                "failed_gh_repos",
                "pending_reports",
                "reports_error",
                "gaps",
            ],
        )

    def test_historical_defaults(self) -> None:
        base = foto().to_dict()
        loaded = Foto.from_dict(
            {k: v for k, v in base.items() if k not in {"gh_errors", "failed_gh_repos",
                                                          "pending_reports", "reports_error",
                                                          "gaps"}}
        )
        self.assertEqual(loaded.gh_errors, ())
        self.assertEqual(loaded.failed_gh_repos, ())
        self.assertEqual(loaded.pending_reports, ())
        self.assertIsNone(loaded.reports_error)
        self.assertEqual(loaded.gaps, ())

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(foto())

    def test_top_level_must_be_a_mapping(self) -> None:
        self.rejects(
            ValueError,
            "Foto payload must be a mapping",
            lambda: Foto.from_dict(42),  # type: ignore[arg-type]
        )
        self.rejects(
            ValueError,
            "Foto payload must be a mapping",
            lambda: Foto.from_dict([]),  # type: ignore[arg-type]
        )

    def test_rejections(self) -> None:
        base = foto().to_dict()
        cases = (
            ("schema_version", True, "field 'schema_version' must be int"),
            ("schema_version", "1", "field 'schema_version' must be int"),
            ("machine", 3, "field 'machine' must be str"),
            ("ao_version", 3, "field 'ao_version' must be str"),
            ("captured_at", 3, "field 'captured_at' must be str"),
            ("projects", 3, "field 'projects' must be a list"),
            ("sessions", 3, "field 'sessions' must be a list"),
            ("reviews", 3, "field 'reviews' must be a list"),
            ("open_prs", 3, "field 'open_prs' must be a list"),
            ("gh_errors", 3, "field 'gh_errors' must be a list of strings"),
            ("gh_errors", [3], "field 'gh_errors' must be a list of strings"),
            ("failed_gh_repos", [3], "field 'failed_gh_repos' must be a list of strings"),
            ("pending_reports", 3, "field 'pending_reports' must be a list"),
            ("reports_error", 3, "field 'reports_error' must be str or None"),
            ("gaps", 3, "field 'gaps' must be a list of objects"),
            ("gaps", [3], "field 'gaps' must be a list of objects"),
        )
        for key, value, message in cases:
            self.rejects(
                ValueError,
                message,
                lambda key=key, value=value: Foto.from_dict({**base, key: value}),
            )
        self.rejects(
            ValueError,
            "invalid RFC3339 timestamp: 'x'",
            lambda: Foto.from_dict({**base, "captured_at": "x"}),
        )
        for key in ("schema_version", "machine", "ao_version", "captured_at",
                    "projects", "sessions", "reviews", "open_prs"):
            payload = {k: v for k, v in base.items() if k != key}
            with self.assertRaises(ValueError):
                Foto.from_dict(payload)

    def test_a_collection_element_that_is_not_an_object_is_rejected(self) -> None:
        base = foto().to_dict()
        for key in ("projects", "sessions", "reviews", "open_prs", "pending_reports"):
            with self.assertRaises(AttributeError):
                Foto.from_dict({**base, key: [3]})


class TestHecho(ModelCase):
    def test_round_trip_and_shape(self) -> None:
        self.assertEqual(
            hecho().to_dict(),
            {
                "kind": "F2_ci_done",
                "project_id": "proj-1",
                "target": "orchestrator",
                "orchestrator_id": "orch-1",
                "fact_key": "f2b:proj-1:34:cafebabe:passing",
                "detected_at": "2026-11-20T12:00:00Z",
                "summary": "CI passing on PR #34",
                "session_id": "sess-1",
                "event_at": "2026-11-20T12:01:02.345678Z",
                "pr_number": 34,
            },
        )
        self.round_trip(hecho())

    def test_key_order(self) -> None:
        self.assertEqual(
            list(hecho().to_dict()),
            [
                "kind",
                "project_id",
                "target",
                "orchestrator_id",
                "fact_key",
                "detected_at",
                "summary",
                "session_id",
                "event_at",
                "pr_number",
            ],
        )

    def test_every_kind_and_target_is_accepted(self) -> None:
        base = hecho().to_dict()
        for kind in VALID_FACT_KINDS:
            self.assertEqual(Hecho.from_dict({**base, "kind": kind}).kind, kind)
        for target in VALID_FACT_TARGETS:
            self.assertEqual(Hecho.from_dict({**base, "target": target}).target, target)

    def test_historical_defaults(self) -> None:
        base = hecho().to_dict()
        loaded = Hecho.from_dict(
            {k: v for k, v in base.items() if k not in {"session_id", "event_at", "pr_number"}}
        )
        self.assertIsNone(loaded.session_id)
        self.assertIsNone(loaded.event_at)
        self.assertIsNone(loaded.pr_number)

    def test_unknown_key_is_ignored(self) -> None:
        self.ignores_unknown(hecho())

    def test_top_level_must_be_a_mapping(self) -> None:
        self.rejects(
            ValueError,
            "Hecho payload must be a mapping",
            lambda: Hecho.from_dict(42),  # type: ignore[arg-type]
        )

    def test_rejections(self) -> None:
        base = hecho().to_dict()
        cases = (
            ("kind", "zzz", "field 'kind' has unexpected value 'zzz'"),
            ("kind", 3, "field 'kind' must be str"),
            ("target", "zzz", "field 'target' has unexpected value 'zzz'"),
            ("orchestrator_id", 3, "field 'orchestrator_id' must be str or None"),
            ("session_id", 3, "field 'session_id' must be str or None"),
            ("event_at", 3, "field 'event_at' must be str or None"),
            ("pr_number", True, "field 'pr_number' must be int or None"),
            ("pr_number", "34", "field 'pr_number' must be int or None"),
            ("fact_key", 3, "field 'fact_key' must be str"),
            ("summary", 3, "field 'summary' must be str"),
        )
        for key, value, message in cases:
            self.rejects(
                ValueError,
                message,
                lambda key=key, value=value: Hecho.from_dict({**base, key: value}),
            )
        self.rejects(
            ValueError,
            "invalid RFC3339 timestamp: 'x'",
            lambda: Hecho.from_dict({**base, "detected_at": "x"}),
        )
        self.rejects(
            ValueError,
            "invalid RFC3339 timestamp: 'x'",
            lambda: Hecho.from_dict({**base, "event_at": "x"}),
        )
        for key in ("kind", "project_id", "target", "fact_key", "detected_at", "summary"):
            payload = {k: v for k, v in base.items() if k != key}
            with self.assertRaises(ValueError):
                Hecho.from_dict(payload)


class TestSharedTimestampShape(unittest.TestCase):
    def test_a_timestamp_accepts_an_offset_and_normalizes_to_utc(self) -> None:
        payload = {**turn().to_dict(), "started_at": "2026-11-20T14:00:00+02:00"}
        self.assertEqual(TurnSnapshot.from_dict(payload).started_at, T0)

    def test_a_timestamp_without_a_zone_is_rejected(self) -> None:
        payload = {**turn().to_dict(), "started_at": "2026-11-20T12:00:00"}
        with self.assertRaises(ValueError):
            TurnSnapshot.from_dict(payload)

    def test_a_naive_datetime_cannot_be_written(self) -> None:
        with self.assertRaises(ValueError):
            TurnSnapshot(
                id="t", state="running", started_at=datetime(2026, 11, 20, 12, 0, 0),
                completed_at=None, error=None,
            ).to_dict()


class TestMessagesNameFieldAndType(unittest.TestCase):
    """The shape errors keep pointing at the field and the type it wanted."""

    CASES = (
        (lambda: ProjectInfo.from_dict({"id": 3}), "id", "str"),
        (lambda: TurnSnapshot.from_dict({**turn().to_dict(), "state": 3}), "state", "str"),
        (lambda: SessionSnapshot.from_dict({**session().to_dict(), "pr_numbers": 3}), "pr_numbers", "list of ints"),
        (lambda: SessionSnapshot.from_dict({**session().to_dict(), "is_terminated": 0}), "is_terminated", "bool"),
        (lambda: ReviewSnapshot.from_dict({**review().to_dict(), "pr_number": True}), "pr_number", "int"),
        (lambda: ReadGap.from_dict({**gap().to_dict(), "project_ids": [3]}), "project_ids", "list of strings"),
        (lambda: Foto.from_dict({**foto().to_dict(), "gaps": [3]}), "gaps", "list of objects"),
        (lambda: Hecho.from_dict({**hecho().to_dict(), "pr_number": True}), "pr_number", "int or None"),
    )

    def test_every_shape_error_names_its_field_and_type(self) -> None:
        for call, field, expected in self.CASES:
            with self.assertRaises(ValueError) as caught:
                call()
            message = str(caught.exception)
            self.assertIn(repr(field), message)
            self.assertIn(expected, message)


if __name__ == "__main__":
    unittest.main()
