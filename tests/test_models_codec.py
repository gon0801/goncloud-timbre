"""Characterization of the leaf ``to_dict`` / ``from_dict`` pairs in ``timbre.models``.

Each frozen dataclass that crosses a JSON boundary is pinned here: the exact dict it
writes, the round trip with every field populated, the defaults a state written before
an optional field existed must keep, and every rejection it makes today (wrong type,
``bool`` where an ``int`` belongs, ``None`` where a value is required, an unknown
``Literal``/``Enum`` value, a malformed collection, and an unknown key it ignores).

The messages are asserted whole because they are the contract the tolerant loaders
depend on: each one names the field and the type it expected. The fixtures and the
base case live in `tests/support/codec_cases.py`; the aggregate models
(`SessionSnapshot`, `Foto`, `Hecho`) are pinned in
`tests/test_models_codec_aggregates.py`.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sys
import unittest

from timbre.models import (
    VALID_CI_STATES,
    VALID_REVIEW_STATUSES,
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

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.codec_cases import (  # noqa: E402
    T0,
    ModelCase,
    foto,
    gap,
    hecho,
    progress,
    project,
    pull_request,
    report,
    review,
    session,
    turn,
)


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
