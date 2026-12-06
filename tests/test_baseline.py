"""The real Foto plus the typed baseline, and the migration cut by `run_tick`."""

from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest import mock

from timbre import TickConfig, run_tick
from timbre.ledger import Baseline, CutMemo
from timbre.models import GapScope, ProjectInfo, PrSnapshot, ReadGap

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldPr, WorldProject, WorldSession  # noqa: E402
from support.detector_fixtures import _make_foto  # noqa: E402

T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
REPO = "git@github.com:owner/repo-1.git"


def _orch(activity: str = "idle", at: datetime = T0) -> WorldSession:
    return WorldSession(
        id="orch-1",
        project_id="proj-1",
        role="orchestrator",
        activity=activity,
        last_activity_at=at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        updated_at=at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _worker(
    session_id: str,
    *,
    activity: str = "idle",
    at: datetime = T0 - timedelta(minutes=10),
    prs: list[int] | None = None,
) -> WorldSession:
    return WorldSession(
        id=session_id,
        project_id="proj-1",
        role="worker",
        status="working",
        activity=activity,
        last_activity_at=at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        updated_at=at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        prs=list(prs or []),
    )


def _world(*, repo: str | None = None) -> AoWorld:
    world = AoWorld()
    world.projects["proj-1"] = WorldProject(id="proj-1", repo=repo)
    world.sessions["orch-1"] = _orch()
    world.sessions["w-known"] = _worker("w-known")
    return world


def _run(state_dir: Path, world: AoWorld, at: datetime = T0):
    return run_tick(
        state_dir=state_dir,
        machine="machine-test",
        runner=world,
        notifier=world.notifier,
        ao_bin="ao",
        gh_bin="gh",
        now=lambda: at,
    )


def _messages(world: AoWorld) -> list[str]:
    return [
        send[send.index("--message") + 1]
        for send in world.sends
        if "--message" in send
    ]


class TestTheNewWorkerEdge(unittest.TestCase):
    def test_an_unreadable_last_foto_no_longer_loses_a_new_workers_f9(self) -> None:
        # B6: the baseline lives in state.json v2, so a damaged last_foto.json cannot
        # hide a worker that appeared after the last successful tick.
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = _world()
            first = _run(state_dir, world, T0)
            self.assertEqual(first.status, "ok")

            # The same damaged file on both trees: base wrote it on tick 1; the head
            # moved it to respaldos, so create it again to make the case identical.
            (state_dir / "last_foto.json").write_text("{not json", encoding="utf-8")
            world.sessions["w-new"] = _worker("w-new", activity="active", at=T0)

            second = _run(state_dir, world, T0 + timedelta(minutes=1))

            self.assertEqual(second.status, "ok")
            messages = _messages(world)
            self.assertEqual(len(messages), 1, messages)
            self.assertIn("F9_worker_new", messages[0])
            self.assertIn("w-new", messages[0])

    def test_the_detector_never_receives_an_altered_foto(self) -> None:
        # The detector gets the real current Foto and a typed baseline; on the base it
        # got a previous Foto that `_merge_last_foto` had already altered (it removed a
        # worker whose F9 had not been delivered).
        from timbre.ledger import Baseline

        import timbre.decide as decide_mod
        import timbre.tick as tick_mod

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = _world()
            self.assertEqual(_run(state_dir, world, T0).status, "ok")

            real_fotos: list[object] = []
            original_read = tick_mod.read_foto

            def spy_read(*args, **kwargs):
                outcome = original_read(*args, **kwargs)
                if hasattr(outcome, "foto"):
                    real_fotos.append(outcome.foto)
                return outcome

            world.sessions["w-new"] = _worker("w-new", activity="active", at=T0)
            world.sessions["orch-1"] = _orch("active", T0)
            with mock.patch.object(tick_mod, "read_foto", side_effect=spy_read):
                self.assertEqual(_run(state_dir, world, T0 + timedelta(minutes=1)).status, "ok")

            captured: list[object] = []
            original = decide_mod.detect

            def spy_head(foto, **kwargs):
                captured.append((foto, kwargs.get("baseline")))
                return original(foto, **kwargs)

            patcher = mock.patch.object(decide_mod, "detect", side_effect=spy_head)

            world.sessions["orch-1"] = _orch("idle", T0 + timedelta(minutes=2))
            with mock.patch.object(tick_mod, "read_foto", side_effect=spy_read), patcher:
                self.assertEqual(_run(state_dir, world, T0 + timedelta(minutes=2)).status, "ok")

            foto, baseline = captured[0]
            self.assertIs(foto, real_fotos[-1])
            self.assertIsInstance(baseline, Baseline)
            self.assertIn(("proj-1", "w-known"), baseline.sessions)
            self.assertNotIn(("proj-1", "w-new"), baseline.sessions)


class TestTheCiEdgeAcrossAGhOutage(unittest.TestCase):
    def test_a_gh_outage_neither_loses_nor_invents_a_ci_edge(self) -> None:
        repo = "owner/repo-1"
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = _world(repo=REPO)
            world.sessions["w-known"] = _worker("w-known", prs=[10, 20])
            world.prs.extend(
                [
                    WorldPr(repo, 10, "sha10", "pending", "2026-11-29T11:55:00Z"),
                    WorldPr(repo, 20, "sha20", "passing", "2026-11-29T11:55:00Z"),
                ]
            )
            self.assertEqual(_run(state_dir, world, T0).status, "ok")
            self.assertEqual(world.sends, [])

            # The repo cannot be read: #10 would finish and #20 turn failing. Neither
            # edge may be reported while the baseline is frozen.
            world.gh_failing.append(repo)
            world.prs[0] = WorldPr(repo, 10, "sha10", "passing", "2026-11-29T12:00:00Z")
            world.prs[1] = WorldPr(repo, 20, "sha20", "failing", "2026-11-29T12:00:00Z")
            second = _run(state_dir, world, T0 + timedelta(minutes=1))
            self.assertEqual(second.status, "ok")
            self.assertEqual(world.sends, [])

            # GitHub recovers: the pending -> done edge sounds once; the passing ->
            # failing PR never sounded and still does not.
            world.gh_failing.clear()
            third = _run(state_dir, world, T0 + timedelta(minutes=2))
            self.assertEqual(third.status, "ok")
            messages = _messages(world)
            self.assertEqual(len(messages), 1, messages)
            self.assertIn("F2_ci_done", messages[0])
            self.assertIn("PR #10", messages[0])
            self.assertNotIn("PR #20", messages[0])


class TestTheBaselineRoundTrip(unittest.TestCase):
    def test_a_full_baseline_returns_identical(self) -> None:
        baseline = Baseline(
            sessions=frozenset({("proj-1", "w-1"), ("proj-2", "w-2")}),
            pr_ci={("proj-1", 10): "pending", ("proj-2", 20): "failing"},
            cuts={
                "f7:proj-1:w-1:2026-11-29T11:50:00Z": CutMemo(
                    project_id="proj-1",
                    session_id="w-1",
                    summary="AO cortó el turno",
                    cut_at=T0,
                )
            },
        )

        payload = baseline.to_dict()

        self.assertEqual(payload["pr_ci"], [["proj-1", 10, "pending"], ["proj-2", 20, "failing"]])
        self.assertEqual(Baseline.from_dict(payload), baseline)
        self.assertEqual(Baseline.from_dict(payload).to_dict(), payload)

    def test_a_never_observed_baseline_keeps_none(self) -> None:
        baseline = Baseline()

        payload = baseline.to_dict()

        self.assertIsNone(payload["sessions"])
        self.assertIsNone(Baseline.from_dict(payload).sessions)
        self.assertEqual(Baseline.from_dict(payload), baseline)

    def test_each_malformed_field_degrades_alone_and_unknown_keys_are_ignored(self) -> None:
        payload = {
            "sessions": "no es una lista",
            "pr_ci": [
                ["proj-1", True, "pending"],
                ["proj-1", 10, "pending"],
                ["proj-2", 20],
                "no es una lista",
            ],
            "cuts": {
                "sin-objeto": "no es un objeto",
                "f7:proj-1:w-1": {
                    "project_id": "proj-1",
                    "summary": "AO cortó el turno",
                    "cut_at": "2026-11-29T12:00:00Z",
                },
            },
            "un_campo_que_timbre_no_conoce": {"lo": "ignora"},
        }

        baseline = Baseline.from_dict(payload)

        self.assertEqual(baseline.sessions, frozenset())
        self.assertEqual(baseline.pr_ci, {("proj-1", 10): "pending"})
        self.assertEqual(set(baseline.cuts), {"f7:proj-1:w-1"})


def _ci_foto(
    *,
    ci: str = "passing",
    repo: str | None = "owner/repo-1",
    failed: tuple[str, ...] = (),
    gap_project: str | None = None,
):
    """A Foto with one open PR and, optionally, an unreadable-PR signal for proj-1."""
    pr = PrSnapshot("proj-1", 10, "OPEN", "sha10", ci, T0)  # type: ignore[arg-type]
    foto = _make_foto(
        T0,
        projects=(ProjectInfo(id="proj-1", github_repo=repo),),
        open_prs=(pr,),
    )
    gaps = (
        (
            ReadGap(
                scope=GapScope.PRS,
                command="gh pr list",
                fault="transient",
                detail="timeout",
                project_ids=(gap_project,),
            ),
        )
        if gap_project is not None
        else ()
    )
    return replace(foto, failed_gh_repos=failed, gaps=gaps)


def _advanced(foto) -> Baseline:
    """Advance a baseline whose caller forgot to pass any frozen project."""
    baseline = Baseline(sessions=frozenset(), pr_ci={("proj-1", 10): "pending"})
    advanced, _ = baseline.advance(
        foto,
        processed=frozenset({"proj-1"}),
        pr_frozen=frozenset(),
        kept_ci=frozenset(),
        delivered=lambda key: False,
        cut_fresh_seconds=3600,
        now=T0 + timedelta(minutes=5),
    )
    return advanced


class TestTheUnreadablePrPolicyHasOneSource(unittest.TestCase):
    """`Foto.pr_unreadable_projects()` decides, also where a caller passes nothing."""

    def test_a_prs_gap_freezes_the_ci_edge_of_its_project(self) -> None:
        foto = _ci_foto(gap_project="proj-1")

        self.assertEqual(foto.pr_unreadable_projects(), frozenset({"proj-1"}))
        self.assertEqual(_advanced(foto).pr_ci, {("proj-1", 10): "pending"})

    def test_a_failed_gh_repo_freezes_its_project_whatever_the_case(self) -> None:
        foto = _ci_foto(failed=("Owner/Repo-1",))

        self.assertEqual(foto.pr_unreadable_projects(), frozenset({"proj-1"}))
        self.assertEqual(_advanced(foto).pr_ci, {("proj-1", 10): "pending"})

    def test_a_readable_project_still_advances(self) -> None:
        foto = _ci_foto()

        self.assertEqual(foto.pr_unreadable_projects(), frozenset())
        self.assertEqual(_advanced(foto).pr_ci, {("proj-1", 10): "passing"})

    def test_from_foto_never_invents_a_ci_edge_from_unreadable_prs(self) -> None:
        # Only `timbre detect --prev-foto` reads from_foto; the exclusion keeps one
        # interpretation of an unreadable repo (deliberate change, PR4 note P2 #5).
        for label, foto in (
            ("prs gap", _ci_foto(gap_project="proj-1")),
            ("failed repo", _ci_foto(failed=("owner/repo-1",))),
        ):
            with self.subTest(case=label):
                self.assertEqual(Baseline.from_foto(foto).pr_ci, {})

        self.assertEqual(
            Baseline.from_foto(_ci_foto()).pr_ci, {("proj-1", 10): "passing"}
        )


if __name__ == "__main__":
    unittest.main()
