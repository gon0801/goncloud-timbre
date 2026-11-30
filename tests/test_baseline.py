"""The real Foto plus the typed baseline, and the migration cut by `run_tick`."""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest import mock

from timbre import TickConfig, run_tick

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldPr, WorldProject, WorldSession  # noqa: E402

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
        from timbre import dispatch

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = _world()
            self.assertEqual(_run(state_dir, world, T0).status, "ok")

            real_fotos: list[object] = []
            original_read = dispatch.read_foto

            def spy_read(*args, **kwargs):
                outcome = original_read(*args, **kwargs)
                if hasattr(outcome, "foto"):
                    real_fotos.append(outcome.foto)
                return outcome

            world.sessions["w-new"] = _worker("w-new", activity="active", at=T0)
            world.sessions["orch-1"] = _orch("active", T0)
            with mock.patch.object(dispatch, "read_foto", side_effect=spy_read):
                self.assertEqual(_run(state_dir, world, T0 + timedelta(minutes=1)).status, "ok")

            captured: list[object] = []
            legacy = hasattr(dispatch, "detect_with_held")

            if legacy:
                original = dispatch.detect_with_held

                def spy_legacy(prev, curr, **kwargs):
                    captured.append(prev)
                    return original(prev, curr, **kwargs)

                patcher = mock.patch.object(dispatch, "detect_with_held", side_effect=spy_legacy)
            else:
                from timbre.ledger import Baseline

                original = dispatch.detect

                def spy_head(foto, **kwargs):
                    captured.append((foto, kwargs.get("baseline")))
                    return original(foto, **kwargs)

                patcher = mock.patch.object(dispatch, "detect", side_effect=spy_head)

            world.sessions["orch-1"] = _orch("idle", T0 + timedelta(minutes=2))
            with mock.patch.object(dispatch, "read_foto", side_effect=spy_read), patcher:
                self.assertEqual(_run(state_dir, world, T0 + timedelta(minutes=2)).status, "ok")

            if legacy:
                prev = captured[0]
                self.assertEqual(
                    {(s.project_id, s.id) for s in prev.sessions},
                    {(s.project_id, s.id) for s in real_fotos[0].sessions},
                    "the detector must see the real previous Foto, not the merged one",
                )
            else:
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


class TestTheMigrationCutInTheSuite(unittest.TestCase):
    """Fixed seeds, exported and re-migrated by `run_tick`, must not change a tick."""

    CASES = ((17, 5), (24, 3), (43, 2))

    def _same(self, seed: int, k: int, *, no_write_first: bool) -> None:
        from replay.harness import Workspace, dump_trace, run_segment
        from replay.scenarios import generate

        scenario = generate(seed)
        offline = scenario.with_offline_at(k) if no_write_first else scenario
        steps = len(scenario.steps)
        with tempfile.TemporaryDirectory() as t1, tempfile.TemporaryDirectory() as t2:
            full = run_segment(offline, Workspace(Path(t1)), 0, steps)
            cut_ws = Workspace(Path(t2))
            first = run_segment(scenario, cut_ws, 0, k, export_after=True)
            rest = run_segment(offline, cut_ws, k, steps)
        expected = json.loads(dump_trace(full))
        got = json.loads(dump_trace(first + rest))
        at = next(
            (
                index
                for index in range(max(len(expected), len(got)))
                if (expected[index] if index < len(expected) else None)
                != (got[index] if index < len(got) else None)
            ),
            None,
        )
        self.assertIsNone(at, f"seed {seed} differs at tick {at} after the cut")

    def test_a_cut_migration_keeps_every_seed(self) -> None:
        for seed, k in self.CASES:
            with self.subTest(seed=seed):
                self._same(seed, k, no_write_first=False)

    def test_a_cut_whose_first_new_tick_does_not_save_keeps_every_seed(self) -> None:
        for seed, k in self.CASES:
            with self.subTest(seed=seed):
                self._same(seed, k, no_write_first=True)


if __name__ == "__main__":
    unittest.main()
