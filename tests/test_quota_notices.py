"""A tick that dies between two quota entry notices must lose neither one.

Two projects enter a provider wait in the same tick. Each entry notice is written as
its own acknowledgment, so the state saved with the first one still carries the
second one pending: the next tick sends it, and never repeats the first.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

from timbre import keys
from timbre.delivery import NotifyResult
from timbre.tick import run_tick
from timbre.ledger import Ledger

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldProject, WorldSession  # noqa: E402

# Real text of the failed turn of 2026-11-24: reset at 19:04:11 UTC+8 -> 11:06:11Z.
QUOTA_ERROR_2411 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit reached '
    'for 5 hour. Your limit will reset at 2026-11-24 19:04:11"}'
)

FAILED_AT = datetime(2026, 11, 24, 9, 2, 0, tzinfo=timezone.utc)
ORCH_AT = datetime(2026, 11, 24, 8, 45, 0, tzinfo=timezone.utc)
FIRST_TICK = datetime(2026, 11, 24, 9, 3, 0, tzinfo=timezone.utc)
SECOND_TICK = datetime(2026, 11, 24, 9, 4, 0, tzinfo=timezone.utc)
THIRD_TICK = datetime(2026, 11, 24, 9, 5, 0, tzinfo=timezone.utc)


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _quota_turn(project_id: str) -> dict[str, object]:
    return {
        "id": f"turn-{project_id}",
        "state": "failed",
        "requestedAt": _stamp(FAILED_AT.replace(minute=1)),
        "completedAt": _stamp(FAILED_AT),
        "errorMessage": QUOTA_ERROR_2411,
    }


def _world() -> AoWorld:
    """Two projects whose workers failed by quota at the same time."""
    world = AoWorld()
    for project_id in ("proj-a", "proj-b"):
        world.projects[project_id] = WorldProject(id=project_id)
        world.sessions[f"orch-{project_id}"] = WorldSession(
            id=f"orch-{project_id}",
            project_id=project_id,
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(ORCH_AT),
            updated_at=_stamp(ORCH_AT),
        )
        world.sessions[f"w-{project_id}"] = WorldSession(
            id=f"w-{project_id}",
            project_id=project_id,
            role="worker",
            activity="idle",
            last_activity_at=_stamp(FAILED_AT),
            updated_at=_stamp(FAILED_AT),
            turns=[_quota_turn(project_id)],
        )
    return world


class _DiesAfterTheFirstNotice:
    """The process is interrupted right after the first entry notice was saved."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def __call__(self, text: str) -> NotifyResult:
        if self.messages:
            raise RuntimeError("interrupted between two quota entry notices")
        self.messages.append(text)
        return NotifyResult(ok=True, detail="sent")


class TestTwoEntryNoticesAcrossACrash(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name)
        self.world = _world()

    def _tick(self, at: datetime, notifier) -> None:
        run_tick(
            state_dir=self.state_dir,
            machine="gon-pc",
            runner=self.world,
            notifier=notifier,
            ao_bin="ao",
            now=lambda: at,
        )

    def test_a_crash_between_two_entry_notices_loses_neither_and_repeats_neither(self) -> None:
        crashing = _DiesAfterTheFirstNotice()
        with self.assertRaises(RuntimeError):
            self._tick(FIRST_TICK, crashing)

        # First tick: exactly A sounded, and only A is acknowledged on disk.
        self.assertEqual(len(crashing.messages), 1)
        self.assertIn("proj-a", crashing.messages[0])
        self.assertIn("Se acabó la cuota", crashing.messages[0])
        saved = Ledger.load(self.state_dir / "state.json")
        self.assertFalse(saved.quota.get("proj-a").notice_pending)
        self.assertTrue(saved.quota.get("proj-b").notice_pending)
        self.assertTrue(saved.marks.delivered(keys.quota_enter("proj-a", "turn-proj-a")))
        self.assertFalse(saved.marks.delivered(keys.quota_enter("proj-b", "turn-proj-b")))

        # Second tick: B sounds once; A never sounds again.
        self._tick(SECOND_TICK, self.world.notifier)
        self.assertEqual(len(self.world.telegrams), 1)
        self.assertIn("proj-b", self.world.telegrams[0])
        self.assertNotIn("proj-a", self.world.telegrams[0])
        after = Ledger.load(self.state_dir / "state.json")
        self.assertFalse(after.quota.get("proj-a").notice_pending)
        self.assertFalse(after.quota.get("proj-b").notice_pending)
        self.assertTrue(after.marks.delivered(keys.quota_enter("proj-b", "turn-proj-b")))

        # A third tick sends nothing: one notice per project, no duplicates.
        self._tick(THIRD_TICK, self.world.notifier)
        self.assertEqual(len(self.world.telegrams), 1)

    def test_the_same_tick_without_a_crash_sends_one_notice_per_project(self) -> None:
        self._tick(FIRST_TICK, self.world.notifier)
        self.assertEqual(len(self.world.telegrams), 2)
        self.assertIn("proj-a", self.world.telegrams[0])
        self.assertIn("proj-b", self.world.telegrams[1])
        saved = Ledger.load(self.state_dir / "state.json")
        self.assertFalse(saved.quota.get("proj-a").notice_pending)
        self.assertFalse(saved.quota.get("proj-b").notice_pending)


if __name__ == "__main__":
    unittest.main()
