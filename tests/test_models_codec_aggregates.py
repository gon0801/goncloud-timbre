"""Characterization of the aggregate ``to_dict`` / ``from_dict`` pairs in ``timbre.models``.

`SessionSnapshot`, `Foto` and `Hecho` compose the leaf models; the fixtures and the
base case live in `tests/support/codec_cases.py`, the leaf models in
`tests/test_models_codec.py`.
"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

from timbre.models import (
    VALID_ACTIVITY_STATES,
    VALID_FACT_KINDS,
    VALID_FACT_TARGETS,
    VALID_SESSION_ROLES,
    Foto,
    Hecho,
    SessionSnapshot,
)

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.codec_cases import (  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
