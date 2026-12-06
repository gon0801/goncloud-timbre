"""`KINDS` is the one table of what is decided per fact kind, and it says what `64a09f4` did.

Before the table, each policy lived in its own spot of `dispatch.py`: the streak rule
`kind_label != "Q_quota_back"` in three places, `_CI_NOTICE_KINDS` for what shares a
notice, and the tuple `("F1_worker_idle", "F6_worker_hung", "F7_turn_cut")` for what
covers an F8. `TestEveryRowAsMeasured` pins each row with literals; the other classes
check that the code reading the table behaves as those spots did.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import unittest

from timbre.detector import detect
from timbre.decide import Notice, ci_edge as _ci_edge, ci_kept_by, plan_notices as _plan_notices
from timbre.models import (
    KINDS,
    SCHEMA_VERSION,
    VALID_FACT_KINDS,
    Deferral,
    Foto,
    Hecho,
    HoldReason,
    KindSpec,
    SessionSnapshot,
    _EDGE_KEPT_ALWAYS,
    parse_utc_timestamp,
)

T0 = parse_utc_timestamp("2026-11-29T10:00:00Z")
ORCH = frozenset({"orchestrator"})
ALWAYS = frozenset(
    {
        HoldReason.QUOTA,
        HoldReason.NONSTANDARD,
        HoldReason.SILENCED,
        Deferral.ORCH_BUSY,
        Deferral.SEND_ERROR,
        Deferral.RECOVER_TRANSIENT,
        Deferral.NO_LIVE_ORCH,
        Deferral.ESCALATED,
    }
)
NONE: frozenset = frozenset()

# kind: (targets, edge, keeps_edge_on, counts_toward_streak, covers_reports, groups_with)
EXPECTED: dict[str, tuple] = {
    "F1_worker_idle": (ORCH, "level", NONE, True, True, frozenset({"F2_ci_done"})),
    "F2_pr_approved": (ORCH, "level", NONE, True, False, NONE),
    "F2_ci_done": (ORCH, "baseline_ci", ALWAYS, True, False, frozenset({"F1_worker_idle"})),
    "F3_review_cancelled": (ORCH, "level", NONE, True, False, NONE),
    "F3_review_stalled": (ORCH, "level", NONE, True, False, NONE),
    "F4_orch_terminated": (frozenset({"david"}), "level", NONE, True, False, NONE),
    "F5_stalled_2h": (frozenset({"orchestrator", "david"}), "level", NONE, True, False, NONE),
    "F6_worker_hung": (ORCH, "level", NONE, True, True, NONE),
    "F7_turn_cut": (ORCH, "baseline_cut", ALWAYS, True, True, NONE),
    "F8_worker_report": (ORCH, "level", NONE, True, False, NONE),
    "F9_worker_new": (ORCH, "baseline_sessions", ALWAYS, True, False, NONE),
    "F10_worker_dead": (ORCH, "level", NONE, True, False, NONE),
    "F11_project_closed": (frozenset({"david"}), "level", NONE, True, False, NONE),
    "Q_quota_back": (ORCH, "level", NONE, False, False, NONE),
}


def _hecho(kind: str, key: str, *, session: str | None = "w1", pr: int | None = None,
           target: str = "orchestrator", at: datetime = T0) -> Hecho:
    return Hecho(
        kind=kind,  # type: ignore[arg-type]
        project_id="p",
        target=target,  # type: ignore[arg-type]
        orchestrator_id="orch",
        fact_key=key,
        detected_at=at,
        summary=f"{kind} summary",
        session_id=session,
        pr_number=pr,
    )


class TestEveryRowAsMeasured(unittest.TestCase):
    def test_one_row_per_fact_kind(self) -> None:
        self.assertEqual(set(KINDS), VALID_FACT_KINDS)
        self.assertEqual(len(KINDS), 14)
        for kind, spec in KINDS.items():
            self.assertIsInstance(spec, KindSpec)
            self.assertEqual(spec.kind, kind)

    def test_each_row_matches_the_code_it_replaces(self) -> None:
        for kind, expected in EXPECTED.items():
            spec = KINDS[kind]  # type: ignore[index]
            with self.subTest(kind=kind):
                self.assertEqual(
                    (spec.targets, spec.edge, spec.keeps_edge_on, spec.counts_toward_streak,
                     spec.covers_reports, spec.groups_with),
                    expected,
                )

    def test_f2b_keeps_its_edge_like_f9_and_f7(self) -> None:
        """PR-F2b (§11 #5): one row, the same evidence rule as F9 and F7."""
        for kind in ("F2_ci_done", "F7_turn_cut", "F9_worker_new"):
            with self.subTest(kind=kind):
                self.assertEqual(KINDS[kind].keeps_edge_on, _EDGE_KEPT_ALWAYS)  # type: ignore[index]
        self.assertIn(HoldReason.SILENCED, _EDGE_KEPT_ALWAYS)
        self.assertIn(Deferral.ESCALATED, _EDGE_KEPT_ALWAYS)

    def test_the_rows_give_back_the_three_scattered_rules(self) -> None:
        self.assertEqual({k for k, s in KINDS.items() if not s.counts_toward_streak}, {"Q_quota_back"})
        self.assertEqual({k for k, s in KINDS.items() if s.groups_with}, {"F1_worker_idle", "F2_ci_done"})
        self.assertEqual(
            {k for k, s in KINDS.items() if s.covers_reports},
            {"F1_worker_idle", "F6_worker_hung", "F7_turn_cut"},
        )

    def test_covers_idle_is_only_f7_and_f10(self) -> None:
        """A notice that answers the worker's F1: the cut and the dead worker."""
        self.assertEqual({k for k, s in KINDS.items() if s.covers_idle}, {"F7_turn_cut", "F10_worker_dead"})

    def test_sticky_is_only_f11(self) -> None:
        """A closed project can sit quiet for weeks; only F11 marks itself sticky in KINDS."""
        self.assertEqual({k for k, s in KINDS.items() if s.sticky}, {"F11_project_closed"})

    def test_the_table_cannot_be_changed_at_run_time(self) -> None:
        with self.assertRaises(TypeError):
            KINDS["F1_worker_idle"] = KINDS["F2_pr_approved"]  # type: ignore[index]


class TestTheCodeReadsTheTable(unittest.TestCase):
    def test_f1_and_f2b_of_one_worker_share_a_notice_and_nothing_else_does(self) -> None:
        hechos = [
            _hecho("F1_worker_idle", "f1:p:w1:t"),
            _hecho("F2_ci_done", "f2b:p:pr7:sha:passing", pr=7),
            _hecho("F6_worker_hung", "f6:p:w1:t"),
            _hecho("F8_worker_report", "f8:p:w1:r1"),
            _hecho("F9_worker_new", "f9:p:w1"),
            _hecho("F2_pr_approved", "f2a:p:pr7:sha", session=None, pr=7),
        ]
        planned = [notice.kind_label for notice, _ in _plan_notices(hechos, {})]
        self.assertEqual(
            planned,
            ["F1_worker_idle+F2_ci_done", "F6_worker_hung", "F8_worker_report", "F9_worker_new",
             "F2_pr_approved"],
        )

    def test_only_a_notice_made_only_of_quota_probes_is_exempt_from_the_streak(self) -> None:
        self.assertFalse(Notice(facts=(_hecho("Q_quota_back", "qback:p:t:0", session=None),)).counts_toward_streak)
        for kind in sorted(VALID_FACT_KINDS - {"Q_quota_back"}):
            with self.subTest(kind=kind):
                self.assertTrue(Notice(facts=(_hecho(kind, f"{kind}:k"),)).counts_toward_streak)

    def test_only_f2b_names_a_ci_edge(self) -> None:
        self.assertEqual(_ci_edge(_hecho("F2_ci_done", "f2b:p:pr7:sha:passing", pr=7)), ("p", 7))
        self.assertIsNone(_ci_edge(_hecho("F2_pr_approved", "f2a:p:pr7:sha", pr=7)))
        self.assertIsNone(_ci_edge(_hecho("F3_review_stalled", "f3b:p:pr7:run", pr=7)))
        self.assertIsNone(_ci_edge(_hecho("F1_worker_idle", "f1:p:w1:t")))

    def test_ci_kept_by_reads_the_f2b_row_and_nothing_else(self) -> None:
        prs = frozenset({("p", 7)})
        for reason in KINDS["F2_ci_done"].keeps_edge_on:
            with self.subTest(reason=reason):
                self.assertEqual(ci_kept_by(reason, prs), prs)
        for reason in (set(HoldReason) | set(Deferral)) - KINDS["F2_ci_done"].keeps_edge_on:
            with self.subTest(reason=reason):
                self.assertEqual(ci_kept_by(reason, prs), frozenset())

    def test_the_detector_sends_each_fact_only_where_its_row_allows(self) -> None:
        worker_at = T0 - timedelta(hours=5)

        def session(sid: str, role: str, activity: str) -> SessionSnapshot:
            return SessionSnapshot(sid, "p", role, "working", activity, False, worker_at, worker_at, ())  # type: ignore[arg-type]

        foto = Foto(SCHEMA_VERSION, "m", "0.15.7", T0, (), (session("orch", "orchestrator", "idle"),
                    session("w1", "worker", "active")), (), ())
        hechos = detect(foto).hechos
        self.assertEqual(
            sorted((h.kind, h.target) for h in hechos),
            [("F5_stalled_2h", "david"), ("F5_stalled_2h", "orchestrator")],
        )
        for hecho in hechos:
            self.assertIn(hecho.target, KINDS[hecho.kind].targets)


if __name__ == "__main__":
    unittest.main()
