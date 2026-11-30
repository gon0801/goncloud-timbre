"""The world and clock the ledger tests share."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldProject, WorldSession  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _dump(payload: object) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _world() -> AoWorld:
    world = AoWorld()
    world.projects["proj-1"] = WorldProject(id="proj-1", repo=None)
    world.sessions["orch-1"] = WorldSession(
        id="orch-1",
        project_id="proj-1",
        role="orchestrator",
        activity="idle",
        last_activity_at="2026-11-29T12:00:00Z",
        updated_at="2026-11-29T12:00:00Z",
    )
    world.sessions["worker-1"] = WorldSession(
        id="worker-1",
        project_id="proj-1",
        role="worker",
        activity="idle",
        last_activity_at="2026-11-29T11:50:00Z",
        updated_at="2026-11-29T11:50:00Z",
    )
    return world


def _run(state_dir: Path, world: AoWorld, at: datetime = T0):
    import timbre

    return timbre.run_tick(
        state_dir=state_dir,
        machine="machine-test",
        runner=world,
        notifier=world.notifier,
        ao_bin="ao",
        gh_bin="gh",
        now=lambda: at,
    )


__all__ = ["ROOT", "T0", "TESTS_DIR", "_dump", "_run", "_world"]
