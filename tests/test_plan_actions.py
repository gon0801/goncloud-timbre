"""The five discriminated notice actions, decided by `decide` and delivered by the tick.

The refactor moved every pre-effect decision out of `delivery`: these tests read the
`Plan` `decide` returns, then run the same cases through the public `run_tick` and
`main` entries so the action types and their outward behaviour stay tied.
"""

from __future__ import annotations

from datetime import timedelta
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from timbre import keys as timbre_keys
from timbre.cli import main
from timbre.decide import decide
from timbre.guard import CmdResult
from timbre.ledger import Ledger, WakeCheck
from timbre.lector import ao_client, read_foto
from timbre.models import FotoOk, format_utc_timestamp
from timbre.plan import (
    DeferNoticeAction,
    EscalateNoticeAction,
    NotifyDavidAction,
    RecoverNoticeAction,
    SendNoticeAction,
)
from timbre.store import SilenceStore
from timbre.tick import TickConfig, TickEnv, run_tick

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.timbre_fixtures import (  # noqa: E402
    FakeAoWorld,
    FakeNotifier,
    _make_ao_session_json,
    _seed_state,
    _utc,
)


def _foto(world: FakeAoWorld, at):
    outcome = read_foto(
        ao_client(world, "ao"),
        machine="mac-test",
        gh_bin="gh",
        now=lambda: at,
    )
    if not isinstance(outcome, FotoOk):
        raise AssertionError(f"the world did not read: {outcome!r}")
    return outcome.foto


def _plan(world: FakeAoWorld, at, ledger: Ledger | None = None):
    return decide(
        _foto(world, at),
        ledger if ledger is not None else Ledger(),
        SilenceStore(),
        TickConfig(),
        default_provider=lambda _pid, _role: None,
    )


def _idle_pair(at: int = 2):
    t_orch = _utc(2026, 11, 22, 10, 0, 0)
    t_worker = t_orch + timedelta(minutes=at)
    return t_orch, t_worker


class TestTheFiveActionsAreDecided(unittest.TestCase):
    def _world(self, *, activity: str = "idle") -> tuple[FakeAoWorld, object, object]:
        t_orch, t_worker = _idle_pair()
        world = FakeAoWorld(
            sessions=[
                _make_ao_session_json(
                    session_id="orch-a",
                    project_id="proj-a",
                    role="orchestrator",
                    activity=activity,
                    last_activity_at=t_orch,
                ),
                _make_ao_session_json(
                    session_id="w-1",
                    project_id="proj-a",
                    role="worker",
                    activity="idle",
                    last_activity_at=t_worker,
                ),
            ]
        )
        return world, t_orch, t_worker

    def test_a_ready_notice_is_a_send_action(self) -> None:
        world, _t_orch, t_worker = self._world()
        plan = _plan(world, _utc(2026, 11, 22, 10, 5, 0))
        sends = [action for action in plan.notices if isinstance(action, SendNoticeAction)]
        self.assertEqual(len(sends), 1)
        self.assertEqual(
            sends[0].fact_key, timbre_keys.f1("proj-a", "w-1", format_utc_timestamp(t_worker))
        )
        self.assertEqual(sends[0].cid, timbre_keys.client_message_id(sends[0].fact_key))

    def test_a_busy_coordinator_is_a_defer_action(self) -> None:
        world, _t_orch, _t_worker = self._world(activity="active")
        plan = _plan(world, _utc(2026, 11, 22, 10, 5, 0))
        defers = [action for action in plan.notices if isinstance(action, DeferNoticeAction)]
        self.assertEqual(len(defers), 1)
        self.assertEqual(defers[0].event_name, "deferred_active")
        self.assertEqual(defers[0].activity, "active")

    def test_a_pending_send_is_a_recover_action(self) -> None:
        world, _t_orch, t_worker = self._world()
        key = timbre_keys.f1("proj-a", "w-1", format_utc_timestamp(t_worker))
        ledger = Ledger()
        ledger.marks.begin(
            (key,),
            cid=timbre_keys.client_message_id(key),
            orch_id="orch-a",
            at=_utc(2026, 11, 22, 10, 3, 0),
            covered=(key,),
            spoken_for=(),
            anchors={},
        )
        plan = _plan(world, _utc(2026, 11, 22, 10, 5, 0), ledger)
        recovers = [action for action in plan.notices if isinstance(action, RecoverNoticeAction)]
        self.assertEqual(len(recovers), 1)
        self.assertIsInstance(recovers[0].fallback, SendNoticeAction)

    def test_two_unanswered_alerts_are_an_escalation_action(self) -> None:
        world, _t_orch, _t_worker = self._world()
        ledger = Ledger()
        for fact_key in ("uno", "dos"):
            ledger.attention.note_sent(
                "proj-a",
                WakeCheck(orch_id="orch-a", fact_key=fact_key, sent_at=None),
            )
        plan = _plan(world, _utc(2026, 11, 22, 10, 5, 0), ledger)
        escalations = [
            action for action in plan.notices if isinstance(action, EscalateNoticeAction)
        ]
        self.assertEqual(len(escalations), 1)
        self.assertTrue(escalations[0].alert.fact_key.startswith("escalate_unresponsive:"))
        self.assertIn("2 avisos seguidos", escalations[0].alert.text)

    def test_a_david_fact_is_a_notify_david_action(self) -> None:
        t_tick = _utc(2026, 11, 22, 10, 5, 0)
        world = FakeAoWorld(
            projects=[{"id": "proj-f4", "repo": None}],
            sessions=[
                _make_ao_session_json(
                    session_id="orch-f4",
                    project_id="proj-f4",
                    role="orchestrator",
                    activity="exited",
                    status="exited",
                    is_terminated=True,
                    last_activity_at=t_tick - timedelta(minutes=5),
                ),
                _make_ao_session_json(
                    session_id="w-f4",
                    project_id="proj-f4",
                    role="worker",
                    activity="idle",
                    last_activity_at=t_tick - timedelta(minutes=1),
                ),
            ],
        )
        plan = _plan(world, t_tick)
        davids = [action for action in plan.notices if isinstance(action, NotifyDavidAction)]
        self.assertEqual(len(davids), 1)
        self.assertEqual(davids[0].alert.kind, "F4_orch_terminated")


class TestTheIntraTickEscalationEdge(unittest.TestCase):
    def test_a_confirmed_recover_makes_the_second_notice_send_instead_of_escalate(
        self,
    ) -> None:
        t_orch = _utc(2026, 11, 22, 10, 0, 0)
        t_tick = _utc(2026, 11, 22, 10, 10, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            t_w1 = t_orch + timedelta(minutes=1)
            t_w2 = t_orch + timedelta(minutes=2)
            key = timbre_keys.f1("proj-a", "w-1", format_utc_timestamp(t_w1))
            cid = timbre_keys.client_message_id(key)
            _seed_state(
                state_dir,
                sent_keys={
                    key: {
                        "status": "pending_send",
                        "updated_at": format_utc_timestamp(t_tick - timedelta(minutes=1)),
                        "client_message_id": cid,
                        "orch_id": "orch-a",
                    }
                },
                unanswered_streak={"proj-a": 2},
            )
            world = FakeAoWorld(
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t_orch,
                    ),
                    _make_ao_session_json(
                        session_id="w-1",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_w1,
                    ),
                    _make_ao_session_json(
                        session_id="w-2",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_w2,
                    ),
                ]
            )
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick,
            )
            self.assertEqual([a["event"] for a in report.actions], ["recovered", "sent"])
            self.assertEqual(notifier.messages, [], "the escalation was replaced by the send")
            self.assertEqual(len(world.send_calls), 2)
            self.assertIn("--recover-only", world.send_calls[0])
            self.assertIn("--message", world.send_calls[1])
            self.assertEqual(
                Ledger.load(state_dir / "state.json").attention.streak("proj-a"), 3
            )

    def test_a_definitive_recover_failure_falls_back_to_the_escalation(self) -> None:
        t_orch = _utc(2026, 11, 22, 10, 0, 0)
        t_worker = t_orch + timedelta(minutes=2)
        t_tick = _utc(2026, 11, 22, 10, 10, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            key = timbre_keys.f1("proj-a", "w-1", format_utc_timestamp(t_worker))
            cid = timbre_keys.client_message_id(key)
            _seed_state(
                state_dir,
                sent_keys={
                    key: {
                        "status": "pending_send",
                        "updated_at": format_utc_timestamp(t_tick - timedelta(minutes=1)),
                        "client_message_id": cid,
                        "orch_id": "orch-a",
                    }
                },
                unanswered_streak={"proj-a": 2},
            )

            def not_found(_cmd):
                return CmdResult(1, "", f"client-message-id {cid} not found in daemon")

            world = FakeAoWorld(
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t_orch,
                    ),
                    _make_ao_session_json(
                        session_id="w-1",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_worker,
                    ),
                ],
                on_send=not_found,
            )
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="mac-test",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: t_tick,
            )
            self.assertEqual(
                [a["event"] for a in report.actions], ["recover_error", "escalated_unresponsive"]
            )
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("2 avisos seguidos", notifier.messages[0])


class TestMainDryRunAndPreviewShareThePlan(unittest.TestCase):
    def test_the_dry_tick_and_the_preview_write_nothing_and_agree(self) -> None:
        t_orch = _utc(2026, 11, 22, 10, 0, 0)
        t_worker = t_orch + timedelta(minutes=2)
        t_tick = _utc(2026, 11, 22, 10, 5, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-a",
                        project_id="proj-a",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=t_orch,
                    ),
                    _make_ao_session_json(
                        session_id="w-1",
                        project_id="proj-a",
                        role="worker",
                        activity="idle",
                        last_activity_at=t_worker,
                    ),
                ]
            )
            notifier = FakeNotifier()
            before = sorted(path.name for path in state_dir.iterdir())
            real_build = TickEnv.build

            def pinned_build(*args, **kwargs):
                if kwargs.get("now") is None:
                    kwargs["now"] = lambda: t_tick
                return real_build(*args, **kwargs)

            with mock.patch.object(TickEnv, "build", side_effect=pinned_build):
                dry_buf = io.StringIO()
                self.assertEqual(
                    main(
                        ["tick", "--dry-run", "--state-dir", str(state_dir), "--json"],
                        runner=world,
                        notifier=notifier,
                        ao_bin="ao",
                        gh_bin="gh",
                        stdout=dry_buf,
                    ),
                    0,
                )
                detect_buf = io.StringIO()
                self.assertEqual(
                    main(
                        ["detect", "--state-dir", str(state_dir), "--json"],
                        runner=world,
                        notifier=notifier,
                        ao_bin="ao",
                        gh_bin="gh",
                        stdout=detect_buf,
                    ),
                    0,
                )
            dry = json.loads(dry_buf.getvalue())
            detected = json.loads(detect_buf.getvalue())
            # The wall clock stamps each run; everything else has to agree.
            without_ts = [
                {key: value for key, value in action.items() if key != "ts"}
                for action in detected["actions"]
            ]
            self.assertEqual(
                without_ts,
                [
                    {key: value for key, value in action.items() if key != "ts"}
                    for action in dry["actions"]
                ],
            )
            self.assertEqual(detected["hechos_count"], dry["hechos_count"])
            self.assertEqual(
                [action["event"] for action in detected["actions"]], ["dry_run_ao_send"]
            )
            self.assertEqual(sorted(path.name for path in state_dir.iterdir()), before)
            self.assertEqual(notifier.messages, [])
            self.assertEqual(world.send_calls, [])


if __name__ == "__main__":
    unittest.main()
