"""`KINDS` is the one table of what is decided per fact kind, and it says what `64a09f4` did.

Before the table, each policy lived in its own spot of `dispatch.py`: the streak rule
`kind_label != "Q_quota_back"` in three places, `_CI_NOTICE_KINDS` for what shares a
notice, and the tuple `("F1_worker_idle", "F6_worker_hung", "F7_turn_cut")` for what
covers an F8. `TestEveryRowAsMeasured` pins each row with literals; the other classes
check that the code reading the table behaves as those spots did.

The CI edge is not a row: a fact keeps its edge while its delivery mark says it was
not delivered, whatever held it. `TestAnUndeliveredF2bSoundsAgain` measures that over
the real tick, one hold per case (Frontera 3).
"""

from __future__ import annotations

from datetime import (
    datetime,
    timedelta,
)
import io
from pathlib import Path
import tempfile
import unittest

from timbre import keys as timbre_keys
from timbre import run_tick
from timbre.cli import main
from timbre.decide import (
    Notice,
    ci_edge as _ci_edge,
    plan_notices as _plan_notices,
)
from timbre.detector import detect
from timbre.ledger import (
    Ledger,
    WakeCheck,
)
from timbre.models import (
    KINDS,
    SCHEMA_VERSION,
    VALID_FACT_KINDS,
    Foto,
    Hecho,
    KindSpec,
    SessionSnapshot,
    parse_utc_timestamp,
)
from timbre.quota import (
    ProviderStopKind,
    QuotaBook,
    QuotaWait,
)
from timbre.store import SilenceStore

from support import _utc
from support.ao_world import (
    AoWorld,
    WorldPr,
    WorldProject,
    WorldSession,
)

T0 = parse_utc_timestamp("2026-11-29T10:00:00Z")
ORCH = frozenset({"orchestrator"})
NONE: frozenset = frozenset()

# kind: (targets, edge, counts_toward_streak, covers_reports, groups_with)
EXPECTED: dict[str, tuple] = {
    "F1_worker_idle": (ORCH, "level", True, True, frozenset({"F2_ci_done"})),
    "F2_pr_approved": (ORCH, "level", True, False, NONE),
    "F2_ci_done": (ORCH, "baseline_ci", True, False, frozenset({"F1_worker_idle"})),
    "F3_review_cancelled": (ORCH, "level", True, False, NONE),
    "F3_review_stalled": (ORCH, "level", True, False, NONE),
    "F4_orch_terminated": (frozenset({"david"}), "level", True, False, NONE),
    "F5_stalled_2h": (frozenset({"orchestrator", "david"}), "level", True, False, NONE),
    "F6_worker_hung": (ORCH, "level", True, True, NONE),
    "F7_turn_cut": (ORCH, "baseline_cut", True, True, NONE),
    "F8_worker_report": (ORCH, "level", True, False, NONE),
    "F9_worker_new": (ORCH, "baseline_sessions", True, False, NONE),
    "F10_worker_dead": (ORCH, "level", True, False, NONE),
    "F11_project_closed": (frozenset({"david"}), "level", True, False, NONE),
    "F12_worker_no_push": (ORCH, "level", False, False, NONE),
    "Q_quota_back": (ORCH, "level", False, False, NONE),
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
        self.assertEqual(len(KINDS), 15)
        for kind, spec in KINDS.items():
            self.assertIsInstance(spec, KindSpec)
            self.assertEqual(spec.kind, kind)

    def test_each_row_matches_the_code_it_replaces(self) -> None:
        for kind, expected in EXPECTED.items():
            spec = KINDS[kind]  # type: ignore[index]
            with self.subTest(kind=kind):
                self.assertEqual(
                    (spec.targets, spec.edge, spec.counts_toward_streak,
                     spec.covers_reports, spec.groups_with),
                    expected,
                )

    def test_the_rows_give_back_the_three_scattered_rules(self) -> None:
        self.assertEqual({k for k, s in KINDS.items() if not s.counts_toward_streak},
                         {"F12_worker_no_push", "Q_quota_back"})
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

    def test_only_f4_bypasses_a_quota_hold(self) -> None:
        """A terminated coordinator is David's to act on, not the waiting coordinator's."""
        self.assertEqual(
            {k for k, s in KINDS.items() if s.bypasses_quota}, {"F4_orch_terminated"}
        )

    def test_only_f8_is_absorbed_by_a_covering_notice(self) -> None:
        self.assertEqual(
            {k for k, s in KINDS.items() if s.absorbed_by_cover}, {"F8_worker_report"}
        )

    def test_the_queued_alert_phase_lives_in_the_row(self) -> None:
        from timbre.models import AlertPhase

        self.assertEqual(
            {k for k, s in KINDS.items() if s.alert_phase is not AlertPhase.EARLY},
            {"F5_stalled_2h"},
        )
        self.assertIs(KINDS["F5_stalled_2h"].alert_phase, AlertPhase.AFTER_QUOTA)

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
        self.assertFalse(Notice(facts=(_hecho("F12_worker_no_push", "f12:p:w1:t"),)).counts_toward_streak)
        self.assertFalse(Notice(facts=(_hecho("Q_quota_back", "qback:p:t:0", session=None),)).counts_toward_streak)
        for kind in sorted(VALID_FACT_KINDS - {"F12_worker_no_push", "Q_quota_back"}):
            with self.subTest(kind=kind):
                self.assertTrue(Notice(facts=(_hecho(kind, f"{kind}:k"),)).counts_toward_streak)

    def test_only_f2b_names_a_ci_edge(self) -> None:
        self.assertEqual(_ci_edge(_hecho("F2_ci_done", "f2b:p:pr7:sha:passing", pr=7)), ("p", 7))
        self.assertIsNone(_ci_edge(_hecho("F2_pr_approved", "f2a:p:pr7:sha", pr=7)))
        self.assertIsNone(_ci_edge(_hecho("F3_review_stalled", "f3b:p:pr7:run", pr=7)))
        self.assertIsNone(_ci_edge(_hecho("F1_worker_idle", "f1:p:w1:t")))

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


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestAnUndeliveredF2bSoundsAgain(unittest.TestCase):
    """Frontera 3: an F2b that was not delivered keeps its edge and sounds once.

    It used to be a table of hold reasons; now the delivery marks decide it, so every
    hold is measured the same way: a silence, a quota, a busy coordinator, a failed
    send and an escalation all leave the fact undelivered, and its edge waits until
    the next tick that can deliver it.
    """

    SHA = "sha-13"
    KEY = "f2b:proj-a:pr13:sha-13:passing"

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name)
        self.world = AoWorld()
        self.world.projects["proj-a"] = WorldProject(
            id="proj-a", repo="https://github.com/owner/repo-1"
        )
        self.world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 24, 9, 0)),
            updated_at=_stamp(_utc(2026, 11, 24, 9, 0)),
        )
        # Settled (idle for 180 s, older than the coordinator): F1 stays quiet and F2b
        # does not wait for a worker that could still push.
        self.world.sessions["w-a"] = WorldSession(
            id="w-a",
            project_id="proj-a",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 24, 8, 57)),
            updated_at=_stamp(_utc(2026, 11, 24, 8, 58)),
            prs=[13],
        )
        self.world.prs.append(
            WorldPr(
                repo="owner/repo-1",
                number=13,
                head_sha=self.SHA,
                ci="pending",
                updated_at=_stamp(_utc(2026, 11, 24, 8, 57)),
            )
        )

    def tick(self, at: datetime) -> object:
        return run_tick(
            state_dir=self.state_dir,
            machine="gon-pc",
            runner=self.world,
            notifier=self.world.notifier,
            ao_bin="ao",
            gh_bin="gh",
            now=lambda: at,
        )

    def silence(self, *argv: str) -> None:
        code = main([*argv, "--state-dir", str(self.state_dir)], stdout=io.StringIO())
        self.assertEqual(code, 0, f"timbre {' '.join(argv)} had to succeed")

    def finish_ci(self, at: datetime) -> None:
        pr = self.world.prs[0]
        pr.ci, pr.updated_at = "passing", _stamp(at)

    def streak(self, count: int) -> None:
        """The coordinator already ignored `count` notices of the project."""
        ledger = Ledger.load(self.state_dir / "state.json")
        for _ in range(count):
            ledger.attention.note_sent(
                "proj-a", WakeCheck(orch_id=None, fact_key=None, sent_at=None)
            )
        ledger.save(self.state_dir / "state.json")

    def hold_in_quota(self, at: datetime) -> None:
        """A provider wait is on disk, the way the quota machine leaves one."""
        ledger = Ledger.load(self.state_dir / "state.json")
        ledger.quota = QuotaBook({
            "proj-a": QuotaWait(
                since=at,
                source_session_id="w-a",
                source_turn_id="turn-q",
                resume_at=None,
                next_check=at + timedelta(hours=1),
                kind=ProviderStopKind.UNKNOWN,
            )
        })
        ledger.save(self.state_dir / "state.json")

    def release_quota(self) -> None:
        ledger = Ledger.load(self.state_dir / "state.json")
        ledger.quota = QuotaBook({})
        ledger.save(self.state_dir / "state.json")

    def assert_sounds_once(self) -> None:
        sent = self.world.sends[-1]
        self.assertNotIn("--recover-only", sent, f"sends: {self.world.sends}")
        self.assertEqual(sent[sent.index("--session") + 1], "orch-a")
        self.assertEqual(
            sent[sent.index("--client-message-id") + 1],
            timbre_keys.client_message_id(self.KEY),
        )
        self.assertIn(
            "[TIMBRE] F2_ci_done (proj-a): PR #13 en sha-13: CI terminó con éxito",
            sent[sent.index("--message") + 1],
        )
        self.assertTrue(Ledger.load(self.state_dir / "state.json").marks.delivered(self.KEY))

    def test_after_a_silence(self) -> None:
        self.tick(_utc(2026, 11, 24, 9, 0))  # The PR is pending: the baseline adopts it.
        self.silence("silence", "add", "proj-a", "--reason", "manual")
        self.finish_ci(_utc(2026, 11, 24, 9, 2))
        self.tick(_utc(2026, 11, 24, 9, 2))
        self.assertEqual(self.world.sends, [], "un proyecto silenciado no despierta al coordinador")

        self.silence("silence", "rm", "proj-a")
        self.tick(_utc(2026, 11, 24, 9, 4))
        self.assert_sounds_once()
        self.tick(_utc(2026, 11, 24, 9, 6))  # Once per episode: the same edge never sounds twice.
        self.assertEqual(len(self.world.sends), 1)

    def test_after_a_quota(self) -> None:
        self.tick(_utc(2026, 11, 24, 9, 0))
        self.hold_in_quota(_utc(2026, 11, 24, 9, 1))
        self.finish_ci(_utc(2026, 11, 24, 9, 2))
        report = self.tick(_utc(2026, 11, 24, 9, 2))
        self.assertEqual(self.world.sends, [], "una cuota retiene el F2b")
        self.assertIn(
            ("held_ci_done", "proj-a", 13),
            [(a["event"], a.get("project_id"), a.get("pr")) for a in report.actions],
        )
        self.assertFalse(Ledger.load(self.state_dir / "state.json").marks.delivered(self.KEY))

        self.release_quota()
        self.tick(_utc(2026, 11, 24, 9, 4))
        self.assert_sounds_once()

    def test_after_a_busy_coordinator(self) -> None:
        self.tick(_utc(2026, 11, 24, 9, 0))
        self.finish_ci(_utc(2026, 11, 24, 9, 2))
        self.world.sessions["orch-a"].activity = "active"
        report = self.tick(_utc(2026, 11, 24, 9, 2))
        self.assertEqual(self.world.sends, [], "un coordinador ocupado no recibe el aviso")
        self.assertIn("deferred_active", [a["event"] for a in report.actions])

        self.world.sessions["orch-a"].activity = "idle"
        self.tick(_utc(2026, 11, 24, 9, 4))
        self.assert_sounds_once()

    def test_after_a_send_error(self) -> None:
        self.tick(_utc(2026, 11, 24, 9, 0))
        self.finish_ci(_utc(2026, 11, 24, 9, 2))
        self.world.send_outcomes = ["fail"]
        self.tick(_utc(2026, 11, 24, 9, 2))
        self.assertEqual(len(self.world.sends), 1, f"sends: {self.world.sends}")
        self.assertFalse(Ledger.load(self.state_dir / "state.json").marks.delivered(self.KEY))

        self.tick(_utc(2026, 11, 24, 9, 4))
        self.assert_sounds_once()

    def test_after_an_escalation(self) -> None:
        self.tick(_utc(2026, 11, 24, 9, 0))
        self.streak(2)
        self.finish_ci(_utc(2026, 11, 24, 9, 2))
        report = self.tick(_utc(2026, 11, 24, 9, 2))
        self.assertEqual(self.world.sends, [], "la escalada silencia el tick, no lo entrega")
        self.assertIn("escalated_unresponsive", [a["event"] for a in report.actions])
        self.assertTrue(
            SilenceStore.load(self.state_dir / "silence.json").is_silenced("proj-a"),
            "la escalada deja el proyecto en silencio",
        )

        self.silence("silence", "rm", "proj-a")
        self.tick(_utc(2026, 11, 24, 9, 4))
        self.assert_sounds_once()


    def test_a_rerun_under_a_silence_keeps_the_pending_baseline_for_the_next_head(self) -> None:
        """A delivered key must not release the edge: the next head still sounds.

        The rerun on the same head derives the key that was delivered before, and the
        silence holds it. That hold keeps the baseline pending, so a head first seen
        already terminal after the silence is news.
        """
        self.tick(_utc(2026, 11, 24, 9, 0))
        self.finish_ci(_utc(2026, 11, 24, 9, 2))
        self.tick(_utc(2026, 11, 24, 9, 2))
        self.assertEqual(len(self.world.sends), 1, "el aviso de sha-13 se entrega")

        self.silence("silence", "add", "proj-a", "--reason", "manual")
        pr = self.world.prs[0]
        pr.ci, pr.updated_at = "pending", _stamp(_utc(2026, 11, 24, 9, 3))  # a rerun on the same head
        self.tick(_utc(2026, 11, 24, 9, 3))
        pr.ci, pr.updated_at = "passing", _stamp(_utc(2026, 11, 24, 9, 4))  # it finishes, same key
        report = self.tick(_utc(2026, 11, 24, 9, 4))
        self.assertEqual(len(self.world.sends), 1, "una clave ya entregada no se repite")
        self.assertIn(
            ("held_ci_done", "proj-a", 13),
            [(a["event"], a.get("project_id"), a.get("pr")) for a in report.actions],
            "el borde del F2b retenido se conserva",
        )

        self.silence("silence", "rm", "proj-a")
        pr.head_sha, pr.ci, pr.updated_at = "sha-14", "failing", _stamp(_utc(2026, 11, 24, 9, 5))
        self.tick(_utc(2026, 11, 24, 9, 5))
        self.assertEqual(len(self.world.sends), 2, f"sends: {self.world.sends}")
        message = self.world.sends[-1][self.world.sends[-1].index("--message") + 1]
        self.assertIn("[TIMBRE] F2_ci_done (proj-a): PR #13 en sha-14: CI terminó con fallo", message)
        self.assertTrue(
            Ledger.load(self.state_dir / "state.json").marks.delivered(
                "f2b:proj-a:pr13:sha-14:failing"
            )
        )


if __name__ == "__main__":
    unittest.main()
