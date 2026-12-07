"""The closed project of 2026-12-06, end to end through `run_tick` and `cli.main`.

Reproduces the real `proj-10` timeline: a live residual audit worker (`sess-20`)
whose last turn ended at 10:01:27Z (report at 10:01:10Z), 0 open PRs, and the
coordinator closing the assignment at 10:02:21Z–10:02:46Z.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from typing import Any

from timbre.cli import main
from timbre.guard import CmdResult
from timbre.lector import ao_client, read_foto
from timbre.models import Foto, format_utc_timestamp, parse_utc_timestamp
from timbre.store import SilenceStore
from timbre.tick import TickConfig, run_tick

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.timbre_fixtures import (  # noqa: E402
    FakeAoWorld,
    FakeNotifier,
    _make_ao_session_json,
    _seed_state,
    _write_reports_db,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ao_0159_session_get_60_orch_closed.json"
PROJECT = "proj-10"
ORCH = "sess-1"
WORKER = "sess-20"
REPO = "owner/repo-1"


def _ts(raw: str) -> datetime:
    return parse_utc_timestamp(raw)


def _worker_payload() -> dict[str, Any]:
    return {
        "transcript": {
            "order": "oldest_first",
            "turns": [
                {
                    "id": "turn-w1",
                    "state": "completed",
                    "requestedAt": "2026-12-06T09:53:40Z",
                    "startedAt": "2026-12-06T09:53:43Z",
                    "completedAt": "2026-12-06T10:01:27Z",
                }
            ],
            "entries": [
                {
                    "id": "id-w1",
                    "kind": "message",
                    "role": "assistant",
                    "origin": "provider",
                    "streaming": False,
                    "createdAt": "2026-12-06T10:01:23Z",
                    "sequence": 114,
                    "turnId": "turn-w1",
                    "text": "<redactado>",
                }
            ],
        }
    }


class TestTheClosedProjectOf20261206(unittest.TestCase):
    def setUp(self) -> None:
        self.closed_payload: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def _open_payload(self) -> dict[str, Any]:
        payload = copy.deepcopy(self.closed_payload)
        payload["transcript"]["entries"][-1]["text"] = "<redactado>"
        return payload

    def _world(
        self,
        *,
        orch_payload: dict[str, Any] | None = None,
        extra_sessions: list[dict[str, Any]] | None = None,
        worker_last_at: datetime = _ts("2026-12-06T10:01:23Z"),
        worker_updated_at: datetime = _ts("2026-12-06T10:01:27Z"),
        orch_last_at: datetime = _ts("2026-12-06T10:02:46Z"),
        data_dir: Path | None = None,
        repo: str | None = f"git@github.com:{REPO}.git",
        gh_errors_by_repo: dict[str, CmdResult] | None = None,
        prs_by_repo: dict[str, list[dict[str, Any]]] | None = None,
        extra_transcripts: dict[str, dict[str, Any]] | None = None,
    ) -> FakeAoWorld:
        sessions = [
            _make_ao_session_json(
                session_id=ORCH,
                project_id=PROJECT,
                role="orchestrator",
                activity="idle",
                last_activity_at=orch_last_at,
                updated_at=orch_last_at,
            ),
            _make_ao_session_json(
                session_id=WORKER,
                project_id=PROJECT,
                role="worker",
                activity="idle",
                last_activity_at=worker_last_at,
                updated_at=worker_updated_at,
            ),
            *(extra_sessions or []),
        ]
        transcripts: dict[str, dict[str, Any]] = {
            ORCH: orch_payload if orch_payload is not None else copy.deepcopy(self.closed_payload),
            WORKER: _worker_payload(),
        }
        if extra_transcripts:
            transcripts.update(extra_transcripts)
        return FakeAoWorld(
            ao_version="0.15.9",
            projects=[{"id": PROJECT, "repo": repo}],
            sessions=sessions,
            transcripts_by_session=transcripts,
            data_dir=str(data_dir) if data_dir is not None else None,
            gh_errors_by_repo=gh_errors_by_repo,
            prs_by_repo=prs_by_repo,
        )

    def _tick(
        self,
        state_dir: Path,
        world: FakeAoWorld,
        at: datetime,
        *,
        notifier: FakeNotifier | None = None,
        config: TickConfig = TickConfig(),
    ):
        return run_tick(
            state_dir=state_dir,
            machine="mac.lan",
            runner=world,
            notifier=notifier or FakeNotifier(),
            ao_bin="ao",
            gh_bin="gh",
            config=config,
            now=lambda: at,
        )

    def _events(self, state_dir: Path) -> list[dict[str, Any]]:
        path = state_dir / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def test_a_declared_closure_stops_f5_and_sends_one_sticky_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            _write_reports_db(
                ao_dir / "ao.db",
                [("rpt-1", WORKER, PROJECT, "needs_input", "2026-12-06 10:01:10 +0000 UTC", "pending")],
            )
            state_dir = Path(td) / "state"
            world = self._world(data_dir=ao_dir)
            notifier = FakeNotifier()

            for stamp in (
                "2026-12-06T10:03:00Z",
                "2026-12-06T12:04:00Z",
                "2026-12-06T14:04:30Z",
                "2026-12-06T16:05:20Z",
            ):
                report = self._tick(state_dir, world, _ts(stamp), notifier=notifier)
                self.assertEqual(report.status, "ok")

            self.assertEqual(world.send_calls, [])
            self.assertEqual(len(notifier.messages), 1)
            self.assertEqual(
                notifier.messages[0],
                "Timbre en MacBook Pro, proyecto proj-10.\n"
                "Encargo cerrado.\n"
                "Resumen: 18 PRs integrados en main, auditoría final aprobada y 0 PRs abiertos.",
            )
            state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            mark = state["sent_keys"][f"f11:{PROJECT}:{ORCH}:id-4"]
            self.assertEqual(mark["status"], "sent")
            self.assertEqual(mark["kind"], "F11_project_closed")
            self.assertIs(mark["sticky"], True)

    def test_without_closure_signal_f5_still_fires_as_today(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            world = self._world(orch_payload=self._open_payload())
            notifier = FakeNotifier()

            report = self._tick(state_dir, world, _ts("2026-12-06T12:04:00Z"), notifier=notifier)
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            msg = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(msg.startswith("[TIMBRE] F5_stalled_2h"), msg)
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("lleva más de 2 horas sin avance", notifier.messages[0])

    def test_residual_worker_activity_after_closure_reopens_and_f5_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            notifier = FakeNotifier()

            # Tick 1: closed at 10:02:21Z -> 1 closure Telegram, 0 F5.
            closed_world = self._world()
            self._tick(state_dir, closed_world, _ts("2026-12-06T10:03:00Z"), notifier=notifier)
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("Encargo cerrado.", notifier.messages[0])

            # Tick 2: residual worker moves at 10:05:00Z -> reopens automatically; at 12:06:00Z F5 resumes.
            reopened_world = self._world(
                worker_last_at=_ts("2026-12-06T10:05:00Z"),
                worker_updated_at=_ts("2026-12-06T10:05:00Z"),
            )
            self._tick(state_dir, reopened_world, _ts("2026-12-06T12:06:00Z"), notifier=notifier)
            self.assertEqual(len(notifier.messages), 2)
            self.assertIn("lleva más de 2 horas sin avance", notifier.messages[1])
            self.assertTrue(
                any(
                    "F5_stalled_2h" in call[call.index("--message") + 1]
                    for call in reopened_world.send_calls
                )
            )

    def test_new_work_reopens_and_a_second_closure_sends_a_second_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            notifier = FakeNotifier()

            # Closure #1.
            self._tick(state_dir, self._world(), _ts("2026-12-06T10:03:00Z"), notifier=notifier)
            self.assertEqual(len(notifier.messages), 1)

            # New worker appears -> reopens and fires F9.
            new_worker = _make_ao_session_json(
                session_id="sess-21",
                project_id=PROJECT,
                role="worker",
                activity="idle",
                last_activity_at=_ts("2026-12-06T10:10:00Z"),
                updated_at=_ts("2026-12-06T10:10:00Z"),
            )
            reopened_world = self._world(extra_sessions=[new_worker])
            self._tick(state_dir, reopened_world, _ts("2026-12-06T10:11:00Z"), notifier=notifier)
            self.assertEqual(len(reopened_world.send_calls), 1)
            msg = reopened_world.send_calls[0][reopened_world.send_calls[0].index("--message") + 1]
            self.assertTrue(msg.startswith("[TIMBRE] F9_worker_new"), msg)
            self.assertEqual(len(notifier.messages), 1)

            # Closure #2 with a new message id -> sends a second Telegram.
            second_payload = copy.deepcopy(self.closed_payload)
            second_payload["transcript"]["turns"].append(
                {
                    "id": "turn-2",
                    "state": "completed",
                    "requestedAt": "2026-12-06T10:20:00Z",
                    "startedAt": "2026-12-06T10:20:00Z",
                    "completedAt": "2026-12-06T10:21:00Z",
                }
            )
            second_payload["transcript"]["entries"].append(
                {
                    "id": "id-9",
                    "kind": "message",
                    "role": "assistant",
                    "origin": "provider",
                    "streaming": False,
                    "createdAt": "2026-12-06T10:20:50Z",
                    "sequence": 610,
                    "turnId": "turn-2",
                    "text": "CIERRE_ENCARGO: Segundo encargo completado y desplegado.",
                }
            )
            second_world = self._world(
                orch_payload=second_payload,
                orch_last_at=_ts("2026-12-06T10:21:00Z"),
                extra_sessions=[new_worker],
            )
            self._tick(state_dir, second_world, _ts("2026-12-06T10:22:00Z"), notifier=notifier)
            self.assertEqual(len(notifier.messages), 2)
            self.assertIn("Segundo encargo completado y desplegado.", notifier.messages[1])
            sent_keys = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["sent_keys"]
            self.assertIs(sent_keys[f"f11:{PROJECT}:{ORCH}:id-4"]["sticky"], True)
            self.assertIs(sent_keys[f"f11:{PROJECT}:{ORCH}:id-9"]["sticky"], True)

    def test_closure_mark_is_sticky_and_survives_seven_day_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            notifier = FakeNotifier()
            world = self._world()

            self._tick(state_dir, world, _ts("2026-12-06T10:03:00Z"), notifier=notifier)
            self.assertEqual(len(notifier.messages), 1)

            # +10 days jump exceeds the 7-day prune TTL: sticky mark must survive with 0 resends.
            self._tick(
                state_dir,
                world,
                _ts("2026-12-06T10:03:00Z") + timedelta(days=10),
                notifier=notifier,
            )
            self.assertEqual(len(notifier.messages), 1)
            self.assertEqual(world.send_calls, [])
            sent_keys = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["sent_keys"]
            self.assertIn(f"f11:{PROJECT}:{ORCH}:id-4", sent_keys)

    def test_failed_closure_telegram_is_queued_retried_and_marked_sticky(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            world = self._world()

            # Tick 1: Telegram fails -> queued in pending_david_alerts.
            failing = FakeNotifier(ok=False, detail="ssh timeout")
            self._tick(state_dir, world, _ts("2026-12-06T10:03:00Z"), notifier=failing)
            state1 = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(state1["pending_david_alerts"]), 1)
            self.assertEqual(state1["pending_david_alerts"][0]["kind"], "F11_project_closed")

            # Tick 2 (even with AO offline, EARLY phase retries): delivered and marked sticky.
            offline_world = self._world()
            offline_world.daemon_offline = True
            recovering = FakeNotifier(ok=True)
            report2 = self._tick(
                state_dir, offline_world, _ts("2026-12-06T10:04:00Z"), notifier=recovering
            )
            self.assertEqual(report2.status, "daemon_offline")
            self.assertEqual(len(recovering.messages), 1)
            self.assertIn("Encargo cerrado.", recovering.messages[0])
            state2 = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state2["pending_david_alerts"], [])
            self.assertIs(state2["sent_keys"][f"f11:{PROJECT}:{ORCH}:id-4"]["sticky"], True)

            # Tick 3 (+10 days, AO back): still 0 repeats.
            later = FakeNotifier(ok=True)
            self._tick(state_dir, world, _ts("2026-12-16T10:04:00Z"), notifier=later)
            self.assertEqual(later.messages, [])

    def test_unreadable_reports_keep_the_project_open_and_do_not_send_f11(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ao_dir = Path(td) / "ao"
            ao_dir.mkdir()
            (ao_dir / "ao.db").write_text("not sqlite", encoding="utf-8")
            state_dir = Path(td) / "state"
            world = self._world(data_dir=ao_dir)
            notifier = FakeNotifier()

            report = self._tick(state_dir, world, _ts("2026-12-06T12:04:00Z"), notifier=notifier)
            self.assertEqual(report.status, "ok")
            self.assertTrue(any("lleva más de 2 horas sin avance" in m for m in notifier.messages))
            self.assertFalse(any("Encargo cerrado." in m for m in notifier.messages))

            # Once ao.db is readable again, closure takes effect and sends F11.
            (ao_dir / "ao.db").unlink()
            _write_reports_db(ao_dir / "ao.db", [])
            self._tick(state_dir, world, _ts("2026-12-06T12:05:00Z"), notifier=notifier)
            self.assertTrue(any("Encargo cerrado." in m for m in notifier.messages))

    def test_gh_failure_keeps_project_open_and_holds_closure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            world = self._world(
                gh_errors_by_repo={REPO: CmdResult(1, "", "HTTP 502 Bad Gateway")}
            )
            notifier = FakeNotifier()

            report = self._tick(state_dir, world, _ts("2026-12-06T12:04:00Z"), notifier=notifier)
            self.assertEqual(report.status, "ok")
            self.assertTrue(any("lleva más de 2 horas sin avance" in m for m in notifier.messages))
            self.assertFalse(any("Encargo cerrado." in m for m in notifier.messages))

            # Once gh recovers with 0 open PRs, closure takes effect and sends F11.
            world.gh_errors_by_repo.clear()
            self._tick(state_dir, world, _ts("2026-12-06T12:05:00Z"), notifier=notifier)
            self.assertTrue(any("Encargo cerrado." in m for m in notifier.messages))

    def test_rules_sync_turn_on_closed_coordinator_does_not_reopen_or_resend(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            notifier = FakeNotifier()

            # Tick 1: closure delivered.
            self._tick(state_dir, self._world(), _ts("2026-12-06T10:03:00Z"), notifier=notifier)
            self.assertEqual(len(notifier.messages), 1)

            # Tick 2: rules sync nudges the coordinator; it replies "Recibido" without moving workers.
            synced_payload = copy.deepcopy(self.closed_payload)
            synced_payload["transcript"]["turns"].append(
                {
                    "id": "turn-sync",
                    "state": "completed",
                    "requestedAt": "2026-12-06T10:30:00Z",
                    "startedAt": "2026-12-06T10:30:00Z",
                    "completedAt": "2026-12-06T10:30:10Z",
                }
            )
            synced_payload["transcript"]["entries"].extend(
                [
                    {
                        "id": "id-sync-in",
                        "kind": "message",
                        "role": "user",
                        "origin": "human",
                        "createdAt": "2026-12-06T10:30:00Z",
                        "sequence": 605,
                        "turnId": "turn-sync",
                        "text": "Reglas actualizadas",
                    },
                    {
                        "id": "id-sync-out",
                        "kind": "message",
                        "role": "assistant",
                        "origin": "provider",
                        "streaming": False,
                        "createdAt": "2026-12-06T10:30:10Z",
                        "sequence": 606,
                        "turnId": "turn-sync",
                        "text": "Reglas leídas; el encargo sigue cerrado.",
                    },
                ]
            )
            synced_world = self._world(
                orch_payload=synced_payload,
                orch_last_at=_ts("2026-12-06T10:30:10Z"),
            )
            self._tick(state_dir, synced_world, _ts("2026-12-06T13:00:00Z"), notifier=notifier)
            self.assertEqual(len(notifier.messages), 1)
            self.assertEqual(synced_world.send_calls, [])

    def test_closing_turn_closes_prior_quota_wait_and_sends_closure_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            _seed_state(
                state_dir,
                quota_wait={
                    PROJECT: {
                        "since": "2026-12-06T09:30:00Z",
                        "source_session_id": ORCH,
                        "source_turn_id": "turn-0",
                        "resume_at": "2026-12-06T12:00:00Z",
                        "next_check": "2026-12-06T10:15:00Z",
                        "kind": "quota_with_time",
                    }
                },
            )
            world = self._world()
            notifier = FakeNotifier()

            report = self._tick(state_dir, world, _ts("2026-12-06T10:03:00Z"), notifier=notifier)
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("Encargo cerrado.", notifier.messages[0])
            state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["quota_wait"], {})

    def test_closure_in_silenced_project_waits_until_unsilenced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            silence = SilenceStore()
            silence.add(PROJECT, "manual", _ts("2026-12-06T10:00:00Z"))
            silence.save(state_dir / "silence.json")
            world = self._world()
            notifier = FakeNotifier()

            self._tick(state_dir, world, _ts("2026-12-06T10:03:00Z"), notifier=notifier)
            self.assertEqual(notifier.messages, [])
            events = self._events(state_dir)
            self.assertTrue(
                any(
                    e.get("event") == "suppressed_silenced" and e.get("kind") == "F11_project_closed"
                    for e in events
                )
            )

            # Remove silence -> closure Telegram goes out once.
            silence.remove(PROJECT)
            silence.save(state_dir / "silence.json")
            self._tick(state_dir, world, _ts("2026-12-06T10:04:00Z"), notifier=notifier)
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("Encargo cerrado.", notifier.messages[0])

    def test_dry_run_announces_closure_telegram_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            world = self._world()
            notifier = FakeNotifier()

            report = self._tick(
                state_dir,
                world,
                _ts("2026-12-06T10:03:00Z"),
                notifier=notifier,
                config=TickConfig(dry_run=True),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(notifier.messages, [])
            self.assertFalse((state_dir / "state.json").exists())
            dry = [a for a in report.actions if a.get("event") == "dry_run_notify_david"]
            self.assertEqual(len(dry), 1)
            self.assertEqual(dry[0]["kind"], "F11_project_closed")
            self.assertEqual(dry[0]["fact_key"], f"f11:{PROJECT}:{ORCH}:id-4")

    def test_detect_state_dir_reproduces_closure_dry_run_tick(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            world = self._world()
            now = _ts("2026-12-06T10:03:00Z")
            dry_report = self._tick(
                state_dir, world, now, config=TickConfig(dry_run=True)
            )
            outcome = read_foto(
                ao_client(world, "ao"),
                machine="mac.lan",
                gh_bin="gh",
                now=lambda: now,
            )
            foto = outcome.foto  # type: ignore[attr-defined]
            self.assertIsInstance(foto, Foto)
            foto_path = Path(td) / "foto.json"
            foto_path.write_text(json.dumps(foto.to_dict()), encoding="utf-8")

            out = io.StringIO()
            code = main(
                ["detect", "--foto", str(foto_path), "--state-dir", str(state_dir), "--json"],
                runner=world,
                ao_bin="ao",
                stdout=out,
            )
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            dry_actions = [
                {k: v for k, v in a.items() if k != "ts"}
                for a in dry_report.actions
                if a.get("event") == "dry_run_notify_david"
            ]
            detect_actions = [
                {k: v for k, v in a.items() if k != "ts"}
                for a in payload["actions"]
                if a.get("event") == "dry_run_notify_david"
            ]
            self.assertEqual(len(dry_actions), 1)
            self.assertEqual(dry_actions[0]["kind"], "F11_project_closed")
            self.assertEqual(dry_actions[0]["fact_key"], f"f11:{PROJECT}:{ORCH}:id-4")
            self.assertEqual(detect_actions, dry_actions)
            self.assertFalse((state_dir / "state.json").exists())

    def test_the_tick_reads_ao_the_same_number_of_times_as_before(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            world = self._world()
            notifier = FakeNotifier()
            self._tick(Path(td) / "state", world, _ts("2026-12-06T10:03:00Z"), notifier=notifier)
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("Encargo cerrado.", notifier.messages[0])
            orch_reads = [
                call for call in world.all_calls
                if call[1:4] == ["session", "get", ORCH] and call[5] == "60"
            ]
            self.assertEqual(len(orch_reads), 1)
            cap_zero = [
                call for call in world.all_calls
                if call[1:4] == ["session", "get", ORCH] and call[7] == "0"
            ]
            self.assertEqual(cap_zero, [])


if __name__ == "__main__":
    unittest.main()
