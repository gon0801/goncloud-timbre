"""`timbre detect --state-dir` must show the plan a dry-run tick would deliver.

The two commands are the same decision over the same state: one prints it and the
other would act on it. So their fact keys, client message ids and hold reasons have
to agree one for one, which is what `decide()` returning a `Plan` makes true (plan
§3.2, §5 #9, §7 PR8).
"""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

from timbre.cli import main
from timbre.ledger import Ledger, Mark
from timbre.lector import read_foto
from timbre.state import atomic_write_json

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldPr, WorldProject, WorldSession  # noqa: E402

REPO = "owner/repo-1"
# The dry-run actions that name a fact and (when they are sends) a client message id.
ANNOUNCED = (
    "dry_run_ao_send",
    "dry_run_recover_only",
    "dry_run_notify_david",
    "dry_run_quota_notify_david",
)


def _utc(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 11, 29, hour, minute, second, tzinfo=timezone.utc)


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _turn(turn_id: str, state: str, started: datetime, completed: datetime | None) -> dict:
    turn: dict = {"id": turn_id, "state": state, "requestedAt": _stamp(started)}
    if completed is not None:
        turn["completedAt"] = _stamp(completed)
    return turn


class TestDetectReproducesTheDryRunTick(unittest.TestCase):
    """One real state with facts, silences/dedup and a grouped notice."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name)
        world = AoWorld()
        world.projects["proj-a"] = WorldProject(id="proj-a", repo=f"https://github.com/{REPO}")
        world.projects["proj-b"] = WorldProject(id="proj-b")
        world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(10, 40)),
            updated_at=_stamp(_utc(10, 40)),
        )
        world.sessions["w-a"] = WorldSession(
            id="w-a",
            project_id="proj-a",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(10, 30)),
            updated_at=_stamp(_utc(10, 41)),
            prs=[12],
            turns=[_turn("t-a", "completed", _utc(10, 20), _utc(10, 30))],
        )
        world.sessions["orch-b"] = WorldSession(
            id="orch-b",
            project_id="proj-b",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(10, 40)),
            updated_at=_stamp(_utc(10, 40)),
        )
        world.sessions["w-b"] = WorldSession(
            id="w-b",
            project_id="proj-b",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(10, 20)),
            updated_at=_stamp(_utc(10, 41)),
            turns=[_turn("t-b", "completed", _utc(10, 10), _utc(10, 20))],
        )
        world.prs.append(WorldPr(REPO, 12, "sha-12", "pending", _utc(10, 35).strftime("%Y-%m-%dT%H:%M:%SZ")))
        world.prs.append(WorldPr(REPO, 13, "sha-13", "pending", _utc(10, 35).strftime("%Y-%m-%dT%H:%M:%SZ")))
        self.world = world

        # One real tick proves the F1 of `w-a`, so the next tick has a delivered fact to
        # dedupe and a CI edge pending -> done to group with a fresh F1.
        self.assertEqual(self.real_tick(_utc(10, 45))["status"], "ok")
        # A new idle spell of `w-a`: its F1 has a fresh key, and the CI edge that finished
        # in this tick goes with it in one notice. `w-b` gets a fresh spell too, which
        # `proj-b`'s silence has to hold.
        self.world.sessions["w-a"].last_activity_at = _stamp(_utc(10, 48))
        self.world.sessions["w-a"].updated_at = _stamp(_utc(10, 49))
        self.world.sessions["w-a"].prs = [12, 13]
        self.world.sessions["w-b"].last_activity_at = _stamp(_utc(10, 48))
        self.world.sessions["w-b"].updated_at = _stamp(_utc(10, 49))
        self.world.prs[1] = WorldPr(
            REPO, 13, "sha-13", "passing", _utc(10, 48).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        # `proj-b` is silenced: its F1 waits, and the reason has to show up in both.
        atomic_write_json(
            self.state_dir / "silence.json",
            {"version": 1, "entries": {"proj-b": {"reason": "manual", "at": _stamp(_utc(10, 49))}}},
        )

    def _cli(self, args: list[str]) -> dict:
        buf = io.StringIO()
        code = main(
            args,
            runner=self.world,
            notifier=self.world.notifier,
            ao_bin="ao",
            gh_bin="gh",
            stdout=buf,
        )
        self.assertEqual(code, 0)
        return json.loads(buf.getvalue())

    def real_tick(self, at: datetime) -> dict:
        return self._cli(["tick", "--state-dir", str(self.state_dir), "--json"])

    def tick(self, at: datetime) -> dict:
        return self._cli(["tick", "--dry-run", "--state-dir", str(self.state_dir), "--json"])

    def detect(self, at: datetime) -> dict:
        return self._cli(["detect", "--state-dir", str(self.state_dir), "--json"])

    def test_detect_reproduces_the_dry_run_tick(self) -> None:
        before = sorted(path.name for path in self.state_dir.iterdir())
        dry = self.tick(_utc(10, 50))
        detected = self.detect(_utc(10, 50))
        after = sorted(path.name for path in self.state_dir.iterdir())
        self.assertEqual(before, after, "detect must not write or create a file")

        announced = [
            (action.get("fact_key"), action.get("client_message_id"))
            for action in dry["actions"]
            if action["event"] in ANNOUNCED
        ]
        plan = detected["plan"]
        decided = (
            [
                (item["fact_key"], None)
                for item in plan["drift"]
                if item["fact_key"] is not None
            ]
            + [
                (item["fact_key"], None)
                for item in plan["unreadable"]
                if item["fact_key"] is not None
            ]
            + [
                (item["fact_key"], None)
                for item in plan["nonstandard"]
                if item["fact_key"] is not None
            ]
            + [(item["fact_key"], None) for item in plan["quota_notices"]]
            + [(item["fact_key"], item["client_message_id"]) for item in plan["notices"]]
        )
        self.assertEqual(decided, announced)
        self.assertNotEqual(announced, [], "the fixture must plan something to deliver")

        held_dry = sorted(
            (action["fact_key"], action["event"])
            for action in dry["actions"]
            if action["event"]
            in ("suppressed_quota_wait", "deferred_nonstandard_activity", "suppressed_silenced",
                "f8_covered_by_notice")
        )
        held_plan = sorted((item["fact_key"], item["reason"]) for item in plan["held"])
        self.assertEqual(held_plan, held_dry)
        self.assertEqual(
            held_dry,
            [
                ("f1:proj-b:w-b:2026-11-29T10:48:00Z", "suppressed_silenced"),
                ("f5:proj-b:2026-11-29T10:48:00Z:9", "suppressed_silenced"),
                ("f5o:proj-b:2026-11-29T10:48:00Z:9", "suppressed_silenced"),
            ],
        )

        # The grouped notice of `proj-a` carries its F1 and its F2b under one key, and
        # its cid is the hash of that key: both sides say so with literals.
        grouped = [item for item in plan["notices"] if item["kind"] == "F1_worker_idle+F2_ci_done"]
        self.assertEqual(len(grouped), 1)
        self.assertEqual(
            grouped[0]["fact_key"],
            "f1:proj-a:w-a:2026-11-29T10:48:00Z|f2b:proj-a:pr13:sha-13:passing",
        )
        self.assertEqual(grouped[0]["client_message_id"], "b2b956f1bd2710809b027ec5")
        self.assertEqual(dry["hechos_count"], 7)
        self.assertEqual(detected["plan"]["hechos_count"], 7)
        # The F1 the first tick already delivered is not planned again.
        self.assertNotIn("f1:proj-a:w-a:2026-11-29T10:30:00Z", [key for key, _ in decided])

    def test_the_human_output_shows_the_same_plan(self) -> None:
        buf = io.StringIO()
        code = main(
            ["detect", "--state-dir", str(self.state_dir)],
            runner=self.world,
            notifier=self.world.notifier,
            ao_bin="ao",
            gh_bin="gh",
            stdout=buf,
        )
        self.assertEqual(code, 0)
        text = buf.getvalue()
        self.assertIn("hechos=7", text)
        self.assertIn(
            "cid=b2b956f1bd2710809b027ec5 key=f1:proj-a:w-a:2026-11-29T10:48:00Z"
            "|f2b:proj-a:pr13:sha-13:passing",
            text,
        )
        self.assertIn("[HOLD suppressed_silenced] project=proj-b", text)

    def test_detect_with_the_old_foto_flags_still_runs(self) -> None:
        foto_path = self.state_dir / "foto.json"
        read = read_foto(
            machine="gon-pc", runner=self.world, ao_bin="ao", gh_bin="gh", now=lambda: _utc(10, 50)
        )
        foto_path.write_text(json.dumps(read.foto.to_dict()), encoding="utf-8")
        buf = io.StringIO()
        code = main(["detect", "--foto", str(foto_path), "--json"], stdout=buf)
        self.assertEqual(code, 0)
        self.assertIn("hechos", json.loads(buf.getvalue()))

    def test_detect_reads_the_delivery_memory_of_the_state(self) -> None:
        # The F5 the first tick delivered lives in `sent_keys`; declaring the F1 of `w-a`
        # delivered makes both commands drop it, because both read the marks.
        ledger = Ledger.load(self.state_dir / "state.json")
        self.assertEqual(ledger.marks.status("f5:proj-a:2026-11-29T10:40:00Z:9"), "sent")
        self.assertTrue(all(isinstance(mark, Mark) for _, mark in ledger.marks.items()))

        ledger.marks.record_david(
            "f1:proj-a:w-a:2026-11-29T10:48:00Z", kind="F1_worker_idle", at=_utc(10, 49)
        )
        ledger.save(self.state_dir / "state.json")

        dry = self.tick(_utc(10, 50))
        detected = self.detect(_utc(10, 50))
        announced = [
            (action.get("fact_key"), action.get("client_message_id"))
            for action in dry["actions"]
            if action["event"] in ANNOUNCED
        ]
        self.assertNotIn(
            "f1:proj-a:w-a:2026-11-29T10:48:00Z",
            [key for key, _ in announced],
        )
        self.assertEqual(
            announced[:1], [("f2b:proj-a:pr13:sha-13:passing", "b76bc5a1bee35176d8f9e72e")]
        )
        self.assertEqual(
            [(item["fact_key"], item["client_message_id"]) for item in detected["plan"]["notices"]],
            announced,
        )


if __name__ == "__main__":
    unittest.main()
