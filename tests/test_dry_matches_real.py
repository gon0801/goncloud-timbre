"""El ensayo decide igual que el tick real: las mismas decisiones, en el mismo orden.

La regla B4 y la supresión del aviso de cuota de un proyecto silenciado se decidían
dentro del outlet, así que solo el tick real las veía: con dos avisos de un proyecto
ya escalado, el real escalaba una vez y suprimía el resto y el ensayo escalaba dos
veces; el aviso de cuota de un proyecto silenciado sonaba en ensayo y no en real.
Estas pruebas corren `run_tick` en los dos modos sobre el mismo escenario y comparan
lo que cada uno decidió: el evento sin el prefijo `dry_run_`, el proyecto y la clave
(Frontera 2 del plan de auditoría, punto 4).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest

from timbre.ledger import Ledger
from timbre.store import SilenceStore
from timbre.tick import TickConfig, TickReport, run_tick

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldProject, WorldSession  # noqa: E402
from support.timbre_fixtures import _seed_state, _utc  # noqa: E402

ORCH_AT = _utc(2026, 11, 22, 10, 0, 0)
TICK_AT = _utc(2026, 11, 22, 10, 10, 0)

# The two F9 keys the escalation tick derives, in the order the workers went idle.
W1_KEY = "f1:proj-a:w-1:2026-11-22T10:01:00Z"
W2_KEY = "f1:proj-a:w-2:2026-11-22T10:02:00Z"

# Real text of the failed turn of 2026-11-24: reset at 19:04:11 UTC+8 -> 11:06:11Z.
QUOTA_ERROR_2411 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit reached '
    'for 5 hour. Your limit will reset at 2026-11-24 19:04:11"}'
)
QUOTA_ORCH_AT = _utc(2026, 11, 24, 8, 45, 0)
QUOTA_FAILED_AT = _utc(2026, 11, 24, 9, 2, 0)
QUOTA_TICK_AT = _utc(2026, 11, 24, 9, 3, 0)
QUOTA_KEY = "quota_enter:proj-a:turn-w-1"
QUOTA_DECISIONS = frozenset(
    {"quota_notice_silenced", "quota_notify_david", "quota_notify", "notified_david"}
)


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _decisions(report: TickReport, only: frozenset[str] | None = None) -> list[tuple]:
    """What the tick decided, as (event without `dry_run_`, project, fact key)."""
    found: list[tuple] = []
    for action in report.actions:
        name = str(action.get("event", ""))
        if name.startswith("dry_run_"):
            name = name[len("dry_run_"):]
        if only is not None and name not in only:
            continue
        found.append((name, action.get("project_id"), action.get("fact_key")))
    return found


def _session(session_id: str, role: str, activity: str, last: datetime) -> WorldSession:
    return WorldSession(
        id=session_id,
        project_id="proj-a",
        role=role,
        activity=activity,
        last_activity_at=_stamp(last),
        updated_at=_stamp(last),
    )


def _escalating_world() -> AoWorld:
    """A project whose coordinator earned its second unanswered notice, two idle workers."""
    world = AoWorld()
    world.projects["proj-a"] = WorldProject(id="proj-a")
    world.sessions["orch-a"] = _session("orch-a", "orchestrator", "idle", ORCH_AT)
    for index in (1, 2):
        at = ORCH_AT + timedelta(minutes=index)
        world.sessions[f"w-{index}"] = _session(f"w-{index}", "worker", "idle", at)
    return world


def _quota_world() -> AoWorld:
    """A project whose worker stopped on a provider quota with an hour."""
    world = AoWorld()
    world.projects["proj-a"] = WorldProject(id="proj-a")
    world.sessions["orch-a"] = _session("orch-a", "orchestrator", "idle", QUOTA_ORCH_AT)
    worker = _session("w-1", "worker", "idle", QUOTA_FAILED_AT)
    worker.turns = [
        {
            "id": "turn-w-1",
            "state": "failed",
            "requestedAt": _stamp(QUOTA_FAILED_AT - timedelta(minutes=1)),
            "completedAt": _stamp(QUOTA_FAILED_AT),
            "errorMessage": QUOTA_ERROR_2411,
        }
    ]
    world.sessions["w-1"] = worker
    return world


class _TickTestCase(unittest.TestCase):
    def tick(
        self,
        world: AoWorld,
        at: datetime,
        *,
        dry_run: bool,
        streak: dict[str, int] | None = None,
        silenced: tuple[str, ...] = (),
    ) -> tuple[TickReport, Path]:
        """Run one tick over its own fresh state directory and hand the directory back."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state_dir = Path(temp.name)
        _seed_state(state_dir, unanswered_streak=streak or {})
        if silenced:
            store = SilenceStore()
            for project_id in silenced:
                store.add(project_id, "manual", at - timedelta(hours=1))
            store.save(state_dir / "silence.json")
        report = run_tick(
            state_dir=state_dir,
            machine="mac-test",
            runner=world,
            notifier=world.notifier,
            ao_bin="ao",
            config=TickConfig(dry_run=dry_run),
            now=lambda: at,
        )
        return report, state_dir


class TestTheTickAndItsRehearsalDecideTheSame(_TickTestCase):
    def test_a_project_that_escalates_decides_the_same_in_both_modes(self) -> None:
        """0.1: two notices of a project with two unanswered notices escalate once (B4)."""
        real_world = _escalating_world()
        real, real_dir = self.tick(real_world, TICK_AT, dry_run=False, streak={"proj-a": 2})
        dry_world = _escalating_world()
        dry, dry_dir = self.tick(dry_world, TICK_AT, dry_run=True, streak={"proj-a": 2})

        self.assertEqual(_decisions(dry), _decisions(real))
        self.assertEqual(
            _decisions(real),
            [
                ("escalated_unresponsive", "proj-a", W1_KEY),
                ("suppressed_silenced", "proj-a", W2_KEY),
            ],
        )
        # One Telegram and one silence in the real tick; the rehearsal writes neither.
        self.assertEqual(len(real_world.telegrams), 1)
        self.assertIn("2 avisos seguidos", real_world.telegrams[0])
        self.assertEqual(
            SilenceStore.load(real_dir / "silence.json").entries["proj-a"]["reason"],
            "orch_unresponsive_2_alerts",
        )
        self.assertEqual(dry_world.telegrams, [])
        self.assertFalse((dry_dir / "silence.json").exists())


class TestASilencedProjectWaitsTheSameInBothModes(_TickTestCase):
    def test_the_quota_notice_of_a_silenced_project_is_suppressed_in_both_modes(self) -> None:
        real_world = _quota_world()
        real, real_dir = self.tick(
            real_world, QUOTA_TICK_AT, dry_run=False, silenced=("proj-a",)
        )
        dry_world = _quota_world()
        dry, dry_dir = self.tick(
            dry_world, QUOTA_TICK_AT, dry_run=True, silenced=("proj-a",)
        )

        self.assertEqual(_decisions(dry, QUOTA_DECISIONS), _decisions(real, QUOTA_DECISIONS))
        self.assertEqual(
            _decisions(real, QUOTA_DECISIONS),
            [("quota_notice_silenced", "proj-a", QUOTA_KEY)],
        )
        # Neither mode asked David; the real wait is acknowledged, not left pending,
        # and the rehearsal leaves no state behind.
        self.assertEqual(real_world.telegrams, [])
        self.assertEqual(dry_world.telegrams, [])
        self.assertFalse(
            Ledger.load(real_dir / "state.json").quota.get("proj-a").notice_pending
        )
        self.assertIsNone(Ledger.load(dry_dir / "state.json").quota.get("proj-a"))
