"""Tick dispatch flows: the action guard, a hung turn and the cut that replaces it."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from typing import Any

from timbre.decide import (
    Notice,
    format_notice_message,
)
from timbre.guard import (
    ActionGuard,
    CmdResult,
    LockViolationError,
)
from timbre.models import (
    DetectorConfig,
    Hecho,
    SessionSnapshot,
)
from timbre.ledger import Ledger
from timbre.tick import TickConfig, run_tick

from support import _utc
from support.timbre_fixtures import (
    _f1_summary,
    _make_ao_session_json,
)
from support.ao_world import AoWorld, FakeTelegram


class TestActionGuard(unittest.TestCase):
    def setUp(self) -> None:
        ts = _utc(2026, 11, 22, 10, 0, 0)
        self.sessions = (
            SessionSnapshot(
                id="orch-1",
                project_id="proj-a",
                role="orchestrator",
                status="working",
                activity="idle",
                is_terminated=False,
                last_activity_at=ts,
                updated_at=ts,
                pr_numbers=(),
            ),
            SessionSnapshot(
                id="orch-dead",
                project_id="proj-b",
                role="orchestrator",
                status="exited",
                activity="exited",
                is_terminated=True,
                last_activity_at=ts,
                updated_at=ts,
                pr_numbers=(),
            ),
            SessionSnapshot(
                id="worker-1",
                project_id="proj-a",
                role="worker",
                status="working",
                activity="idle",
                is_terminated=False,
                last_activity_at=ts,
                updated_at=ts,
                pr_numbers=(),
            ),
        )
        self.guard = ActionGuard(self.sessions)

    def test_blocks_forbidden_subcommands(self) -> None:
        for forbidden in ("restore", "kill", "spawn", "merge", "automation", "delete", "exec"):
            with self.subTest(subcommand=forbidden):
                with self.assertRaises(LockViolationError):
                    self.guard.assert_allowed_subcommand(forbidden)
        self.guard.assert_allowed_subcommand("send")

    def test_blocks_worker_and_terminated_orchestrator(self) -> None:
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "worker-1", "[TIMBRE] hi", client_message_id="abc123"
            )
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "orch-dead", "[TIMBRE] hi", client_message_id="abc123"
            )
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "unknown-id", "[TIMBRE] hi", client_message_id="abc123"
            )

    def test_blocks_missing_prefix_and_oversized_message(self) -> None:
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "orch-1", "no prefix here", client_message_id="abc123"
            )
        too_long = "[TIMBRE] " + ("x" * 392)
        self.assertEqual(len(too_long), 401)
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "orch-1", too_long, client_message_id="abc123"
            )
        exact_400 = "[TIMBRE] " + ("x" * 391)
        argv = self.guard.build_ao_send_argv(
            "ao", "orch-1", exact_400, client_message_id="abc123"
        )
        self.assertEqual(
            argv,
            [
                "ao",
                "send",
                "--session",
                "orch-1",
                "--steer",
                "--client-message-id",
                "abc123",
                "--message",
                exact_400,
            ],
        )

    def test_blocks_empty_client_message_id_and_builds_recover_only(self) -> None:
        with self.assertRaises(LockViolationError):
            self.guard.build_ao_send_argv(
                "ao", "orch-1", "[TIMBRE] ok", client_message_id=""
            )
        argv = self.guard.build_ao_send_argv(
            "ao", "orch-1", "", client_message_id="cid-1", recover_only=True
        )
        self.assertEqual(
            argv,
            [
                "ao",
                "send",
                "--session",
                "orch-1",
                "--steer",
                "--client-message-id",
                "cid-1",
                "--recover-only",
            ],
        )

    def test_notice_message_truncates_safely(self) -> None:
        hecho = Hecho(
            kind="F1_worker_idle",
            project_id="proj-a",
            target="orchestrator",
            orchestrator_id="orch-1",
            fact_key="f1:proj-a:w1:2026-11-22T10:00:00Z",
            detected_at=_utc(2026, 11, 22, 10, 5, 0),
            summary="A" * 500,
        )
        msg = format_notice_message(Notice(facts=(hecho,)))
        self.assertTrue(msg.startswith("[TIMBRE] "))
        self.assertLessEqual(len(msg), 400)
        self.assertTrue(msg.endswith("..."))

    def test_f1_notice_carries_the_report_reading_instructions(self) -> None:
        hecho = Hecho(
            kind="F1_worker_idle",
            project_id="goncloud-orbit",
            target="orchestrator",
            orchestrator_id="goncloud-orbit-32",
            fact_key="f1:goncloud-orbit:goncloud-orbit-34:2026-11-23T19:36:16Z",
            detected_at=_utc(2026, 11, 23, 19, 40, 0),
            summary=_f1_summary("goncloud-orbit-34", 226),
            session_id="goncloud-orbit-34",
        )
        msg = format_notice_message(Notice(facts=(hecho,)))
        self.assertLessEqual(len(msg), 400)
        self.assertIn("ao session get goncloud-orbit-34 --transcript 20", msg)
        self.assertIn("lote en segundo plano", msg)
        self.assertIn("reportes viejos", msg)

    def test_f1_notice_stays_within_the_cap_with_a_four_digit_idle(self) -> None:
        hecho = Hecho(
            kind="F1_worker_idle",
            project_id="comparativa-encargos-1g3jgj4r",
            target="orchestrator",
            orchestrator_id="comparativa-encargos-1g3jgj4r-2",
            fact_key="f1:comparativa-encargos-1g3jgj4r:comparativa-encargos-1g3jgj4r-3:x",
            detected_at=_utc(2026, 11, 23, 19, 40, 0),
            summary=_f1_summary("comparativa-encargos-1g3jgj4r-3", 7200),
            session_id="comparativa-encargos-1g3jgj4r-3",
        )
        self.assertLessEqual(len(format_notice_message(Notice(facts=(hecho,)))), 400)


class TestHungTurnFromTheRealStop(unittest.TestCase):
    """2026-11-24: goncloud-orbit-35 stayed `active` with no new entry for 15+ min.

    The fixture is a trimmed, redacted copy of the real `ao session get` payload for
    that session while it hung: one open turn, and the last entry at 00:47:40Z.
    """

    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ao_0153_session_get_20_hung_turn.json"
    TICK_AT = _utc(2026, 11, 24, 0, 58, 0)
    ONLY_SILENCE = TickConfig(detector=DetectorConfig(worker_no_push_seconds=10**9))

    def setUp(self) -> None:
        self.payload = json.loads(self.FIXTURE.read_text(encoding="utf-8"))
        self.session_id = self.payload["session"]["id"]
        self.project_id = self.payload["session"]["projectId"]

    def _world(self, payload: dict[str, Any] | None = None) -> AoWorld:
        return AoWorld(
            projects=[{"id": self.project_id, "repo": None}],
            sessions=[
                _make_ao_session_json(
                    session_id="goncloud-orbit-32",
                    project_id=self.project_id,
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=_utc(2026, 11, 24, 0, 46, 0),
                ),
                _make_ao_session_json(
                    session_id=self.session_id,
                    project_id=self.project_id,
                    role="worker",
                    activity="active",
                    last_activity_at=_utc(2026, 11, 24, 0, 47, 40),
                ),
            ],
            transcripts_by_session={self.session_id: payload or self.payload},
        )

    def test_hung_turn_wakes_the_coordinator_once_with_the_real_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._world()
            notifier = FakeTelegram()

            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: self.TICK_AT,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            sent = world.send_calls[0]
            self.assertIn("--session", sent)
            self.assertEqual(sent[sent.index("--session") + 1], "goncloud-orbit-32")
            message = sent[sent.index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F6_worker_hung"))
            self.assertIn(self.session_id, message)
            self.assertIn("2026-11-24T00:47:40Z", message)
            self.assertIn("sin avance", message)
            self.assertIn("último paso: command: (redacted)", message)
            self.assertIn(f"ao session get {self.session_id} --transcript 60", message)
            self.assertIn("sin cambiar de modelo", message)
            self.assertLessEqual(len(message), 400)
            self.assertEqual(notifier.messages, [])

            # The same stop point must not sound twice: same simulator, so the
            # counter would catch a duplicate send.
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 0, 59, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.send_calls), 1)

    def test_the_notice_sounds_at_the_first_tick_past_the_threshold(self) -> None:
        # The worker's last output was 00:47:40Z. With the automation entry of
        # 00:49:25Z counted as progress, the first sounding tick would be 00:59:25Z.
        for tick_at, expected in (
            (_utc(2026, 11, 24, 0, 57, 39), 0),
            (_utc(2026, 11, 24, 0, 57, 40), 1),
        ):
            with self.subTest(tick_at=tick_at):
                with tempfile.TemporaryDirectory() as td:
                    world = self._world()
                    report = run_tick(
                        state_dir=Path(td),
                        machine="Gon-PC",
                        runner=world,
                        notifier=FakeTelegram(),
                        ao_bin="ao",
                        now=lambda: tick_at,
                        config=self.ONLY_SILENCE,
                    )
                    self.assertEqual(report.status, "ok")
                    self.assertEqual(len(world.send_calls), expected)
                    if expected:
                        message = world.send_calls[0][
                            world.send_calls[0].index("--message") + 1
                        ]
                        self.assertIn("600s sin avance", message)

    def test_a_worker_that_keeps_writing_new_entries_stays_quiet(self) -> None:
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["entries"].append(
            {"kind": "activity", "activityKind": "command", "createdAt": "2026-11-24T00:57:40Z"}
        )
        with tempfile.TemporaryDirectory() as td:
            world = self._world(payload)
            report = run_tick(
                state_dir=Path(td),
                machine="Gon-PC",
                runner=world,
                notifier=FakeTelegram(),
                ao_bin="ao",
                now=lambda: self.TICK_AT,
                config=self.ONLY_SILENCE,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.send_calls, [])
            self.assertEqual(report.hechos_count, 0)

    def test_a_worker_busy_for_45_minutes_without_a_push_wakes_the_coordinator_once(self) -> None:
        """The same turn, still writing: no silence to report, and nothing new on GitHub."""
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["entries"].append(
            {"kind": "activity", "activityKind": "command", "createdAt": "2026-11-24T00:57:40Z"}
        )
        with tempfile.TemporaryDirectory() as td:
            world = self._world(payload)
            for minute in (58, 59):
                run_tick(state_dir=Path(td), machine="Gon-PC", runner=world, notifier=FakeTelegram(),
                         ao_bin="ao", now=lambda: _utc(2026, 11, 24, 0, minute, 0))
            (call,) = world.send_calls
        self.assertIn("goncloud-orbit-32", call)
        self.assertIn(f"{self.session_id} lleva 55 min activo sin subir nada", call[call.index("--message") + 1])

    def test_a_busy_worker_notice_never_silences_a_project_at_the_streak_limit(self) -> None:
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["entries"].append(
            {"kind": "activity", "activityKind": "command", "createdAt": "2026-11-24T00:57:40Z"}
        )
        with tempfile.TemporaryDirectory() as td:
            world, notifier = self._world(payload), FakeTelegram()
            run_tick(state_dir=Path(td), machine="Gon-PC", runner=world, notifier=notifier, ao_bin="ao",
                     now=lambda: self.TICK_AT, config=TickConfig(max_unanswered_alerts=0))
        self.assertEqual(len(world.send_calls), 1)
        self.assertEqual(notifier.messages, [])

    def test_hung_notice_fits_the_message_cap_with_the_longest_ids(self) -> None:
        payload = json.loads(json.dumps(self.payload))
        payload["session"]["id"] = "comparativa-encargos-1g3jgj4r-3"
        payload["session"]["projectId"] = "comparativa-encargos-1g3jgj4r"
        for entry in reversed(payload["transcript"]["entries"]):
            if entry.get("role") != "user":
                entry["summary"] = "x" * 200
                break
        with tempfile.TemporaryDirectory() as td:
            world = AoWorld(
                projects=[{"id": "comparativa-encargos-1g3jgj4r", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="comparativa-encargos-1g3jgj4r-1",
                        project_id="comparativa-encargos-1g3jgj4r",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 0, 46, 0),
                    ),
                    _make_ao_session_json(
                        session_id="comparativa-encargos-1g3jgj4r-3",
                        project_id="comparativa-encargos-1g3jgj4r",
                        role="worker",
                        activity="active",
                        last_activity_at=_utc(2026, 11, 24, 0, 47, 40),
                    ),
                ],
                transcripts_by_session={"comparativa-encargos-1g3jgj4r-3": payload},
            )
            report = run_tick(
                state_dir=Path(td),
                machine="Gon-PC",
                runner=world,
                notifier=FakeTelegram(),
                ao_bin="ao",
                now=lambda: self.TICK_AT,
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertLessEqual(len(message), 400)
            self.assertNotIn("...", message)
            self.assertIn("sin cambiar de modelo", message)
            self.assertIn("x" * 20, message)

    def _cut_payload(self) -> dict[str, Any]:
        """The real shape right after the cut: turn 1 failed, turn 2 already running."""
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["turns"] = [
            {
                "id": "e37336fe-66cb-46b7-b29a-c080e614b326",
                "state": "failed",
                "requestedAt": "2026-11-24T00:02:00Z",
                "startedAt": "2026-11-24T00:02:08Z",
                "completedAt": "2026-11-24T01:03:06Z",
                "errorMessage": (
                    'ACP session/prompt: {"code":-32603,"message":"provider stopped '
                    'responding: no ACP output for 15m0s; failing the stalled prompt",'
                    '"data":{"providerData":{"ao.promptStalled":true}}}'
                ),
            },
            {
                "id": "4e700320-7745-4392-b7f1-83326fcf5111",
                "state": "running",
                "requestedAt": "2026-11-24T00:49:25Z",
                "startedAt": "2026-11-24T01:03:06Z",
                "completedAt": None,
            },
        ]
        # Entry 104 of the real transcript: the successor's first output, five
        # seconds after the cut. It must not hide the cut from the coordinator.
        payload["transcript"]["entries"].append(
            {
                "kind": "activity",
                "activityKind": "reasoning",
                "summary": "(redacted)",
                "createdAt": "2026-11-24T01:03:11Z",
                "turnId": "4e700320-7745-4392-b7f1-83326fcf5111",
            }
        )
        return payload

    def test_a_cut_turn_wakes_the_coordinator_even_with_the_next_turn_running(self) -> None:
        payload = self._cut_payload()
        with tempfile.TemporaryDirectory() as td:
            world = self._world(payload)
            report = run_tick(
                state_dir=Path(td),
                machine="Gon-PC",
                runner=world,
                notifier=FakeTelegram(),
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 4, 0),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F7_turn_cut"))
            self.assertIn("por falta de respuesta", message)
            self.assertIn("2026-11-24T01:03:06Z", message)
            self.assertLessEqual(len(message), 400)

    def test_a_cut_seen_while_the_coordinator_was_busy_is_still_delivered(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeTelegram()

            # Tick 1: the coordinator is working, so the notice is deferred.
            busy = self._world(self._cut_payload())
            busy.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="active",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 30),
            )
            first = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=busy,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 4, 0),
            )
            self.assertEqual(first.status, "ok")
            self.assertEqual(busy.send_calls, [])
            self.assertEqual(
                sorted(a["event"] for a in first.actions),
                ["cut_pending", "deferred_active"],
            )

            # Tick 2: the coordinator is free, but AO's window no longer shows the
            # cut turn. The remembered notice still has to arrive.
            later = self._world()
            later.transcripts_by_session[self.session_id] = {
                "session": self.payload["session"],
                "transcript": {
                    "entries": [
                        {"kind": "activity", "activityKind": "command",
                         "createdAt": "2026-11-24T01:04:30Z"}
                    ],
                    "turns": [
                        {
                            "id": "4e700320-7745-4392-b7f1-83326fcf5111",
                            "state": "running",
                            "startedAt": "2026-11-24T01:03:06Z",
                        }
                    ],
                },
            }
            later.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 30),
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 5, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(later.send_calls), 1)
            message = later.send_calls[0][later.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F7_turn_cut"))
            self.assertIn("por falta de respuesta", message)

            # Tick 3: delivered once, never again.
            third = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 6, 0),
            )
            self.assertEqual(third.status, "ok")
            self.assertEqual(len(later.send_calls), 1)
            state = Ledger.load(state_dir / "state.json")
            self.assertEqual(tuple(state.baseline.cuts), ())

    def _window_without_the_cut(self, latest_entry: str = "2026-11-24T01:04:30Z") -> dict[str, Any]:
        return {
            "session": self.payload["session"],
            "transcript": {
                "entries": [
                    {
                        "kind": "activity",
                        "activityKind": "command",
                        "createdAt": latest_entry,
                    }
                ],
                "turns": [
                    {
                        "id": "4e700320-7745-4392-b7f1-83326fcf5111",
                        "state": "running",
                        "startedAt": "2026-11-24T01:03:06Z",
                    }
                ],
            },
        }

    def _busy_tick(self, state_dir: Path, notifier: FakeTelegram, at: datetime) -> None:
        busy = self._world(self._cut_payload())
        busy.sessions[0] = _make_ao_session_json(
            session_id="goncloud-orbit-32",
            project_id=self.project_id,
            role="orchestrator",
            activity="active",
            last_activity_at=_utc(2026, 11, 24, 1, 3, 30),
        )
        report = run_tick(
            state_dir=state_dir,
            machine="Gon-PC",
            runner=busy,
            notifier=notifier,
            ao_bin="ao",
            now=lambda: at,
        )
        self.assertEqual(report.status, "ok")
        self.assertEqual(busy.send_calls, [])

    def test_a_remembered_cut_expires_with_the_cut_not_with_the_reading(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeTelegram()
            # First seen 14 min 53 s after the cut: still worth telling.
            self._busy_tick(state_dir, notifier, _utc(2026, 11, 24, 1, 17, 59))
            world = self._world()
            world.transcripts_by_session[self.session_id] = self._window_without_the_cut(
                "2026-11-24T01:18:00Z"
            )
            late = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 18, 30),
            )
            self.assertEqual(late.status, "ok")
            self.assertEqual(world.send_calls, [])
            self.assertIn("cut_expired", [a["event"] for a in late.actions])
            state = Ledger.load(state_dir / "state.json")
            self.assertEqual(tuple(state.baseline.cuts), ())

    def test_a_remembered_cut_goes_to_the_orchestrator_that_is_alive_now(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeTelegram()
            self._busy_tick(state_dir, notifier, _utc(2026, 11, 24, 1, 4, 0))

            world = self._world()
            world.transcripts_by_session[self.session_id] = self._window_without_the_cut()
            world.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                status="exited",
                is_terminated=True,
                last_activity_at=_utc(2026, 11, 24, 1, 4, 0),
            )
            world.sessions.append(
                _make_ao_session_json(
                    session_id="goncloud-orbit-40",
                    project_id=self.project_id,
                    role="orchestrator",
                    activity="idle",
                    last_activity_at=_utc(2026, 11, 24, 1, 4, 40),
                )
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 5, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            sent = world.send_calls[0]
            self.assertEqual(sent[sent.index("--session") + 1], "goncloud-orbit-40")

    def test_a_remembered_cut_replaces_that_sessions_f1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeTelegram()
            self._busy_tick(state_dir, notifier, _utc(2026, 11, 24, 1, 4, 0))

            world = self._world()
            world.transcripts_by_session[self.session_id] = self._window_without_the_cut()
            # The worker now looks idle, so F1 would fire for the same stop.
            world.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 30),
            )
            world.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 0),
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 7, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F7_turn_cut"))

            # The replaced F1 must not come back once the cut is gone.
            third = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 8, 0),
            )
            self.assertEqual(third.status, "ok")
            self.assertEqual(len(world.send_calls), 1)

    def test_a_directly_delivered_cut_covers_the_idle_spell_it_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeTelegram()
            # Tick 1 delivers the cut, and the worker is idle by then.
            world = self._world(self._cut_payload())
            world.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 6),
            )
            first = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 4, 0),
            )
            self.assertEqual(first.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            state = Ledger.load(state_dir / "state.json")
            self.assertIn(
                f"f1:{self.project_id}:{self.session_id}:2026-11-24T01:03:06Z",
                [key for _, mark in state.marks.items() for key in mark.spoken_for],
            )

            # Tick 2: AO no longer shows the cut and the worker still looks idle for
            # the same spell. No second notice for the same episode.
            later = self._world()
            later.transcripts_by_session[self.session_id] = self._window_without_the_cut(
                "2026-11-24T01:05:00Z"
            )
            later.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 6),
            )
            later.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 0),
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 6, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertEqual(later.send_calls, [])
            self.assertEqual(second.actions, ())

    def test_a_cut_that_never_arrives_leaves_the_f1_free_to_sound(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeTelegram()
            # The coordinator is busy, so the cut is only remembered.
            self._busy_tick(state_dir, notifier, _utc(2026, 11, 24, 1, 17, 59))

            # Still busy, and now the worker looks idle for the cut's own spell: the
            # replayed cut displaces that F1 while it waits.
            idle_worker = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 15, 0),
            )
            busy = self._world(self._window_without_the_cut("2026-11-24T01:15:30Z"))
            busy.sessions[1] = idle_worker
            busy.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="active",
                last_activity_at=_utc(2026, 11, 24, 1, 14, 0),
            )
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=busy,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 18, 0),
            )
            self.assertEqual(second.status, "ok")
            self.assertIn("deferred_active", [a["event"] for a in second.actions])

            # The cut expires before delivery; that same F1 has to sound now.
            world = self._world()
            world.transcripts_by_session[self.session_id] = self._window_without_the_cut(
                "2026-11-24T01:19:00Z"
            )
            world.sessions[1] = idle_worker
            world.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 14, 0),
            )
            later = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 20, 0),
            )
            self.assertEqual(later.status, "ok")
            self.assertEqual(len(world.send_calls), 1)
            message = world.send_calls[0][world.send_calls[0].index("--message") + 1]
            self.assertTrue(message.startswith("[TIMBRE] F1_worker_idle"))
            # It is the same idle spell the cut displaced, now reported on its own.
            final_state = Ledger.load(state_dir / "state.json")
            self.assertTrue(
                final_state.marks.delivered(
                    f"f1:{self.project_id}:{self.session_id}:2026-11-24T01:15:00Z"
                )
            )

    def test_recovering_a_lost_cut_covers_the_spell_it_was_sent_with(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            notifier = FakeTelegram()
            responses = [
                CmdResult(1, "", "transient ipc write error"),
                CmdResult(0, "ok", ""),
            ]

            def handle_send(cmd: list[str]) -> CmdResult:
                return responses.pop(0) if responses else CmdResult(0, "ok", "")

            # Tick 1: the cut notice reaches the daemon but the confirmation is lost.
            world = self._world(self._cut_payload())
            world.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 3, 6),
            )
            world.on_send = handle_send
            first = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 4, 0),
            )
            self.assertEqual(first.status, "ok")
            state = Ledger.load(state_dir / "state.json")
            cut_key = "f7:goncloud-orbit:goncloud-orbit-35:e37336fe-66cb-46b7-b29a-c080e614b326"
            self.assertEqual(state.marks.status(cut_key), "pending_send")
            self.assertIn(
                f"f1:{self.project_id}:{self.session_id}:2026-11-24T01:03:06Z",
                state.marks.get(cut_key).spoken_for,
            )

            # Tick 2: the worker moved on before the confirmation arrived. Recovery
            # must cover the spell the message was sent with, not the new one.
            later = self._world()
            later.transcripts_by_session[self.session_id] = self._window_without_the_cut(
                "2026-11-24T01:05:00Z"
            )
            later.sessions[1] = _make_ao_session_json(
                session_id=self.session_id,
                project_id=self.project_id,
                role="worker",
                activity="idle",
                status="commented",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 30),
            )
            later.sessions[0] = _make_ao_session_json(
                session_id="goncloud-orbit-32",
                project_id=self.project_id,
                role="orchestrator",
                activity="idle",
                last_activity_at=_utc(2026, 11, 24, 1, 4, 0),
            )
            later.on_send = handle_send
            second = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 6, 0),
            )
            self.assertEqual(second.status, "ok")
            recovered = Ledger.load(state_dir / "state.json")
            self.assertIn(
                f"f1:{self.project_id}:{self.session_id}:2026-11-24T01:03:06Z",
                [key for _, mark in recovered.marks.items() for key in mark.spoken_for],
            )
            self.assertEqual(recovered.marks.status(cut_key), "sent")

            # The new spell is still free to sound.
            third = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=later,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 1, 7, 0),
            )
            self.assertEqual(third.status, "ok")
            sent_messages = [
                call[call.index("--message") + 1] for call in later.send_calls if "--message" in call
            ]
            self.assertTrue(any(m.startswith("[TIMBRE] F1_worker_idle") for m in sent_messages))

    def test_a_quota_failure_does_not_block_a_session_that_resumed(self) -> None:
        payload = json.loads(json.dumps(self.payload))
        payload["transcript"]["turns"] = [
            {
                "id": "quota-turn",
                "state": "failed",
                "requestedAt": "2026-11-24T00:40:00Z",
                "startedAt": "2026-11-24T00:40:05Z",
                "completedAt": "2026-11-24T00:50:00Z",
                "errorMessage": "provider.quota: usage limit reached for this 5 hour window",
            },
            {
                "id": "resumed-turn",
                "state": "running",
                "requestedAt": "2026-11-24T00:54:00Z",
                "startedAt": "2026-11-24T00:54:00Z",
            },
        ]
        payload["transcript"]["entries"].append(
            {"kind": "activity", "activityKind": "command", "createdAt": "2026-11-24T00:55:00Z"}
        )
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = self._world(payload)
            notifier = FakeTelegram()
            report = run_tick(
                state_dir=state_dir,
                machine="Gon-PC",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 0, 56, 0),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(notifier.messages, [])
            state = Ledger.load(state_dir / "state.json")
            self.assertTrue(state.quota.is_empty())
            self.assertEqual(world.send_calls, [])


if __name__ == "__main__":
    unittest.main()
