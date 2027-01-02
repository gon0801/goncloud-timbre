"""A worker busy in circles: active for 45 minutes and nothing new on its PR."""

from __future__ import annotations

from dataclasses import replace
import unittest

from timbre import ProjectInfo, TurnSnapshot, detect
from timbre.models import MAX_NOTICE_LEN, Foto, PrSnapshot, ProgressSnapshot, notice_head

from support.detector_fixtures import _make_foto, _session, _ts


class TestActiveWithoutAPush(unittest.TestCase):
    """The real 2027-01-01 case: a worker brute-forced one drawing for 90 minutes.

    Its turn started at 23:26:00Z, two minutes after the last push, and every rule
    stayed quiet because the transcript never stopped moving.
    """

    TURN_AT = "2027-01-01T23:26:00Z"
    PUSH_AT = "2027-01-01T23:24:14Z"

    def _foto(
        self,
        now: str,
        *,
        push_at: str = PUSH_AT,
        progress_at: str | None = None,
        failed_repos: tuple[str, ...] = (),
        **worker: object,
    ) -> Foto:
        orch = _session("orch", "proj", role="orchestrator", status="working", last_activity_at=_ts(now))
        spinning = replace(
            _session("w-1", "proj", status="working", activity="active",
                     last_activity_at=_ts(self.TURN_AT), pr_numbers=(490,)),
            progress=ProgressSnapshot(last_entry_at=_ts(progress_at or now), last_step="command", turn_id="t-1"),
            open_turn=TurnSnapshot(id="t-1", state="running", started_at=_ts(self.TURN_AT),
                                   completed_at=None, error=None),
        )
        foto = _make_foto(
            _ts(now),
            projects=(ProjectInfo(id="proj", github_repo="owner/repo-1"),),
            sessions=(orch, replace(spinning, **worker)),
            open_prs=(PrSnapshot("proj", 490, "OPEN", "a" * 40, "passing", _ts(push_at)),),
        )
        return replace(foto, failed_gh_repos=failed_repos)

    def _facts(self, foto: Foto) -> list[tuple[str, str]]:
        return [(h.kind, h.fact_key) for h in detect(foto).hechos]

    def test_it_sounds_at_45_minutes_and_keeps_its_key(self) -> None:
        expected = [("F12_worker_no_push", "f12:proj:w-1:t-1")]
        self.assertEqual(self._facts(self._foto("2027-01-02T00:10:59Z")), [])
        self.assertEqual(self._facts(self._foto("2027-01-02T00:11:00Z")), expected)
        self.assertEqual(self._facts(self._foto("2027-01-02T00:56:00Z")), expected)

    def test_a_push_restarts_the_count(self) -> None:
        push = "2027-01-02T00:05:00Z"
        self.assertEqual(self._facts(self._foto("2027-01-02T00:49:59Z", push_at=push)), [])
        self.assertEqual(
            self._facts(self._foto("2027-01-02T00:50:00Z", push_at=push)),
            [("F12_worker_no_push", "f12:proj:w-1:t-1")],
        )

    def test_a_worker_without_a_pr_counts_from_its_turn(self) -> None:
        self.assertEqual(
            self._facts(self._foto("2027-01-02T00:11:00Z", pr_numbers=())),
            [("F12_worker_no_push", "f12:proj:w-1:t-1")],
        )

    def test_closing_a_pr_never_sounds_the_turn_twice(self) -> None:
        both = self._foto("2027-01-02T00:56:00Z", pr_numbers=(490, 491))
        other = PrSnapshot("proj", 491, "OPEN", "b" * 40, "passing", _ts("2027-01-02T00:10:00Z"))
        before = self._facts(replace(both, open_prs=(*both.open_prs, other)))
        self.assertEqual(before, [("F12_worker_no_push", "f12:proj:w-1:t-1")])
        self.assertEqual(self._facts(both), before)
        self.assertEqual(self._facts(self._foto("2027-01-02T00:56:00Z")), before)

    def test_a_later_turn_sounds_again_even_with_an_old_closed_pr(self) -> None:
        turn = TurnSnapshot(id="t-2", state="running", started_at=_ts("2027-01-02T02:00:00Z"),
                            completed_at=None, error=None)
        foto = self._foto("2027-01-02T02:45:00Z", pr_numbers=(490, 491), open_turn=turn)
        self.assertEqual(self._facts(foto), [("F12_worker_no_push", "f12:proj:w-1:t-2")])

    def test_a_silent_worker_gets_only_the_f6(self) -> None:
        foto = self._foto("2027-01-02T00:30:00Z", progress_at="2027-01-02T00:10:00Z")
        self.assertEqual([kind for kind, _ in self._facts(foto)], ["F6_worker_hung"])

    def test_it_stays_quiet_when_it_cannot_know_or_nobody_works(self) -> None:
        now = "2027-01-02T00:30:00Z"
        cases = {
            "unreadable repo": self._foto(now, failed_repos=("owner/repo-1",)),
            "waiting for a person": self._foto(now, activity="waiting_input"),
            "no open turn": self._foto(now, open_turn=None),
            "terminated": self._foto(now, is_terminated=True),
            "merged": self._foto(now, status="merged"),
        }
        for name, foto in cases.items():
            with self.subTest(name):
                self.assertNotIn("F12_worker_no_push", [kind for kind, _ in self._facts(foto)])

    def test_the_notice_says_what_to_do_and_fits(self) -> None:
        (hecho,) = detect(self._foto("2027-01-02T00:11:00Z")).hechos
        self.assertEqual(hecho.target, "orchestrator")
        self.assertIn("w-1 lleva 45 min activo sin subir nada", hecho.summary)
        self.assertIn("ao session get w-1 --transcript 40", hecho.summary)
        self.assertIn("prueba larga, no hagas nada", hecho.summary)
        self.assertLessEqual(len(notice_head(hecho.kind, "proj") + hecho.summary), MAX_NOTICE_LEN)


if __name__ == "__main__":
    unittest.main()
