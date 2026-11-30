"""State fixtures and the PR4 mirror shared by the split ledger tests."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest import mock

from timbre import keys
from timbre.ledger import Baseline, Ledger
from timbre.models import format_utc_timestamp
from timbre.store import OsLock, atomic_write_json

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldFault, WorldProject, WorldPr, WorldSession  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
STATE_FIXTURES = ROOT / "tests" / "fixtures" / "state"
MACHINES = ("mac", "mini", "pc")
T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
DEAD_QUOTA_FIELDS = ("tz_label", "error_excerpt", "david_notified_at")


def _dump(payload: object) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _normalized_v1(payload: dict) -> dict:
    """The live file without the fields PR4 declares dead."""
    expected = copy.deepcopy(payload)
    expected.pop("hourly_sends", None)
    for wait in expected.get("quota_wait", {}).values():
        for dead in DEAD_QUOTA_FIELDS:
            wait.pop(dead, None)
    for check in expected.get("last_alert_check", {}).values():
        check.pop("orch_last_at", None)
    for key, cut in list((expected.get("pending_cuts") or {}).items()):
        cut_at = cut.get("cut_at") or cut.get("detected_at")
        project_id = cut.get("project_id")
        summary = cut.get("summary")
        if not isinstance(project_id, str) or not isinstance(summary, str) or not cut_at:
            expected["pending_cuts"].pop(key, None)
            continue
        normalized = {"project_id": project_id, "summary": summary, "cut_at": cut_at}
        if isinstance(cut.get("session_id"), str):
            normalized["session_id"] = cut["session_id"]
        expected["pending_cuts"][key] = normalized
    return expected


def _foto_payload(
    *,
    sessions: list[tuple[str, str]],
    prs: list[tuple[str, int, str]] = (),
    at: datetime = T0,
) -> dict:
    stamp = format_utc_timestamp(at)
    return {
        "schema_version": 1,
        "machine": "machine-test",
        "ao_version": "0.15.3",
        "captured_at": stamp,
        "projects": [],
        "sessions": [
            {
                "id": sid,
                "project_id": pid,
                "role": "worker",
                "status": "working",
                "activity": "idle",
                "is_terminated": False,
                "last_activity_at": stamp,
                "updated_at": stamp,
                "pr_numbers": [],
                "last_turn": None,
                "activity_detail": None,
                "progress": None,
                "open_turn": None,
                "failed_turns": [],
                "completed_turns": [],
                "progress_readable": True,
                "progress_covers_turn": True,
            }
            for pid, sid in sessions
        ],
        "reviews": [],
        "open_prs": [
            {
                "project_id": pid,
                "number": number,
                "state": "OPEN",
                "head_sha": "",
                "ci_state": ci,
                "updated_at": stamp,
            }
            for pid, number, ci in prs
        ],
        "gh_errors": [],
        "failed_gh_repos": [],
        "pending_reports": [],
        "reports_error": None,
        "gaps": [],
    }


# -- the three machines -------------------------------------------------------------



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


def _pending_edge_setup() -> tuple[dict, dict]:
    """A v1 file with a known worker and one pending CI, and last_foto that agrees."""
    f9_key = keys.f9("proj-1", "worker-1")
    state = {
        "version": 1,
        "sent_keys": {
            f9_key: {
                "status": "sent",
                "updated_at": "2026-11-29T11:55:00Z",
                "target": "orchestrator",
                "kind": "F9_worker_new",
            }
        },
    }
    foto = _foto_payload(
        sessions=[("proj-1", "worker-1")],
        prs=[("proj-1", 10, "pending")],
    )
    return state, foto




class _Pr4State:
    """What PR4's loader reads out of a `state.json`, field by field.

    A live mirror of the merge `a5235b0`: `version` 1 and 2 are known, a v2 mark keeps
    `status` and `covered_idle` and drops `spoken_for`, `sticky` and `anchor`, and the
    only coverage the old code can see is `covered_idle`, at the top level
    (`Ledger.covered_spell`) and on a pending mark (`Marks.covered_spell`).
    `action` is the filter chain of its `run_tick`: coverage first, then a delivered
    mark, then a pending one that becomes a `--recover-only`.
    """

    def __init__(self, payload: dict) -> None:
        self.version = payload.get("version", 1)
        self.marks: dict[str, dict] = {}
        for key, raw in (payload.get("sent_keys") or {}).items():
            if not isinstance(raw, dict):
                continue
            covered = raw.get("covered_idle")
            self.marks[key] = {
                "status": raw.get("status"),
                "covered_idle": dict(covered) if isinstance(covered, dict) else {},
            }
        root = payload.get("covered_idle")
        self.covered = dict(root) if isinstance(root, dict) else {}

    def covered_spell(self, session_id: str) -> str | None:
        return self.covered.get(session_id)

    def action(self, project_id: str, session_id: str, spell: str) -> str:
        """`send`, `recover` or `skip` for one F1 fact, as PR4 decides it."""
        fact_key = keys.f1(project_id, session_id, spell)
        if self.covered_spell(session_id) == spell:
            return "skip"  # `_is_covered_idle`: a delivered notice already said it
        mark = self.marks.get(fact_key)
        if mark is not None and mark["status"] == "sent":
            return "skip"
        if mark is not None and mark["status"] == "pending_send":
            return "recover"
        return "send"

    def recover(self, fact_key: str) -> dict[str, str]:
        """A recovery that succeeds: `confirm` drops the lists, `cover_spells` keeps
        the spells the recovered notice spoke for in the top-level map."""
        recorded = dict((self.marks.get(fact_key) or {}).get("covered_idle") or {})
        self.marks[fact_key] = {"status": "sent", "covered_idle": {}}
        self.covered.update(recorded)
        return recorded


__all__ = [
    "DEAD_QUOTA_FIELDS",
    "MACHINES",
    "ROOT",
    "STATE_FIXTURES",
    "T0",
    "TESTS_DIR",
    "_Pr4State",
    "_dump",
    "_foto_payload",
    "_normalized_v1",
    "_pending_edge_setup",
    "_run",
    "_world",
]
