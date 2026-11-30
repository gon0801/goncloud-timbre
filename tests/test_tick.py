"""The David queue by phases, and the telegrams a tick delivers through `run_tick`.

A queued Telegram is retried in the phase its kind belongs to: `EARLY` before AO is
read, `AFTER_FOTO` once a live coordinator is known, `AFTER_QUOTA` after the provider
machines ran. These tests drive the real entry point (`run_tick`) with alerts queued
in all three phases and assert the exact order of the Telegrams and the discards.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

from timbre import run_tick
from timbre.ledger import AlertPhase, Ledger, PHASE_BY_KIND, QueuedAlert

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.ao_world import AoWorld, WorldProject, WorldSession  # noqa: E402


def _utc(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 11, 24, hour, minute, second, tzinfo=timezone.utc)


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _turn(
    turn_id: str,
    state: str,
    started: datetime,
    completed: datetime | None = None,
    error: str | None = None,
) -> dict[str, object]:
    turn: dict[str, object] = {
        "id": turn_id,
        "state": state,
        "requestedAt": _stamp(started),
    }
    if completed is not None:
        turn["completedAt"] = _stamp(completed)
    if error is not None:
        turn["errorMessage"] = error
    return turn


class TestTheThreeAlertPhases(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name)
        self.world = AoWorld()
        self.world.projects["proj-a"] = WorldProject(id="proj-a")
        self.world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(self.at(8, 50)),
            updated_at=_stamp(self.at(8, 50)),
        )

    def at(self, hour: int, minute: int, second: int = 0) -> datetime:
        return _utc(hour, minute, second)

    def worker(self, session_id: str, *turns: dict[str, object]) -> None:
        self.world.sessions[session_id] = WorldSession(
            id=session_id,
            project_id="proj-a",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(max(
                datetime.fromisoformat(str(t["completedAt"]).replace("Z", "+00:00"))
                for t in turns
            )),
            updated_at=_stamp(self.at(9, 1)),
            turns=list(turns),
        )

    def tick(self, at: datetime) -> object:
        return run_tick(
            state_dir=self.state_dir,
            machine="gon-pc",
            runner=self.world,
            notifier=self.world.notifier,
            ao_bin="ao",
            gh_bin="gh",
            now=lambda: at,
        )

    def wait(self) -> object:
        return Ledger.load(self.state_dir / "state.json").quota.get("proj-a")

    def test_failed_quota_notice_and_due_probe_wait_for_a_live_coordinator(self) -> None:
        orchestrator = self.world.sessions.pop("orch-a")
        self.world.telegram_failing = True
        self.worker(
            "worker-a",
            _turn("quota", "failed", self.at(9, 0), self.at(9, 1), "Usage limit reached"),
        )
        self.tick(self.at(9, 2))
        self.assertEqual(len(self.world.telegrams), 1)
        saved = Ledger.load(self.state_dir / "state.json")
        self.assertEqual([a.kind for a in saved.alerts.entries()], ["quota_wait"])

        self.world.telegram_failing = False
        self.tick(self.at(9, 17))
        self.assertEqual(len(self.world.telegrams), 1)
        self.assertEqual(self.world.sends, [])

        self.world.sessions["orch-a"] = orchestrator
        self.tick(self.at(9, 18))
        self.tick(self.at(9, 19))
        self.assertEqual(len(self.world.telegrams), 2)  # One failed attempt, one delivery.
        self.assertEqual(len(self.world.sends), 1)
        self.assertIn("Q_quota_back", " ".join(self.world.sends[0]))
        self.assertFalse(Ledger.load(self.state_dir / "state.json").alerts)

    def test_the_three_phases_send_and_discard_in_order(self) -> None:
        self.assertEqual(
            (PHASE_BY_KIND["quota_wait"], PHASE_BY_KIND["F5_stalled_2h"]),
            (AlertPhase.AFTER_FOTO, AlertPhase.AFTER_QUOTA),
        )
        self.assertEqual(AlertPhase.EARLY.value, 1)
        self.assertEqual(AlertPhase.AFTER_FOTO.value, 2)
        self.assertEqual(AlertPhase.AFTER_QUOTA.value, 3)

        # proj-b is silenced, so its F5 waits for AFTER_QUOTA and is discarded there.
        from timbre.store import SilenceStore

        silence = SilenceStore.load(self.state_dir / "silence.json")
        silence.add("proj-b", "prueba", self.at(9, 0))
        silence.save(self.state_dir / "silence.json")

        ledger = Ledger.load(self.state_dir / "state.json")
        ledger.alerts.push(
            QueuedAlert(
                fact_key="f4:proj-a:old",
                text="[TIMBRE] F4_orch_terminated (proj-a): aviso temprano",
                queued_at=self.at(9, 0),
                kind="F4_orch_terminated",
                project_id="proj-a",
            )
        )
        ledger.alerts.push(
            QueuedAlert(
                fact_key="quota_enter:proj-a:turn",
                text="[TIMBRE] quota_wait (proj-a): aviso tras foto",
                queued_at=self.at(9, 0),
                kind="quota_wait",
                project_id="proj-a",
            )
        )
        ledger.alerts.push(
            QueuedAlert(
                fact_key="f5:proj-b:2026-11-24T07:00:00Z:0",
                text="[TIMBRE] F5_stalled_2h (proj-b): aviso tardio",
                queued_at=self.at(9, 0),
                kind="F5_stalled_2h",
                project_id="proj-b",
            )
        )
        ledger.save(self.state_dir / "state.json")

        report = self.tick(self.at(9, 2))
        self.assertEqual(
            self.world.telegrams,
            [
                "[TIMBRE] F4_orch_terminated (proj-a): aviso temprano",
                "[TIMBRE] quota_wait (proj-a): aviso tras foto",
            ],
        )
        retry_events = [
            (a["event"], a["fact_key"])
            for a in report.actions
            if str(a.get("event", "")).startswith("david_")
        ]
        self.assertEqual(
            retry_events,
            [
                ("david_retry_sent", "f4:proj-a:old"),
                ("david_retry_sent", "quota_enter:proj-a:turn"),
                ("david_alert_dropped_silenced", "f5:proj-b:2026-11-24T07:00:00Z:0"),
            ],
        )


class TestEveryRetriedAlertLeavesTheQueueAtOnce(unittest.TestCase):
    """§17 note 24: a Telegram that went out is off the queue before the next one."""

    def test_a_crash_between_two_early_alerts_does_not_repeat_the_first(self) -> None:
        from timbre.delivery import NotifyResult

        first = "cli_drift:m:0.15.7:ao status --json"
        second = "unreadable:m:proj-a:2026-11-24T08:00:00Z"

        class _Notifier:
            def __init__(self, fail_on: int | None = None) -> None:
                self.calls: list[str] = []
                self.fail_on = fail_on

            def __call__(self, text: str) -> NotifyResult:
                self.calls.append(text)
                if self.fail_on is not None and len(self.calls) == self.fail_on:
                    raise RuntimeError("la red se cayó a mitad del lote")
                return NotifyResult(ok=True, detail="sent")

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            ledger = Ledger.load(state_dir / "state.json")
            for key, text in ((first, "primer aviso"), (second, "segundo aviso")):
                ledger.alerts.push(
                    QueuedAlert(
                        fact_key=key,
                        text=text,
                        queued_at=_utc(8, 50),
                        kind="cli_contract_error",
                        project_id=None,
                    )
                )
            ledger.save(state_dir / "state.json")

            # AO down: the EARLY phase is the only thing the tick does, so nothing else
            # touches the queue and the crash is the only variable.
            world = AoWorld()
            world.daemon_offline = True
            crashing = _Notifier(fail_on=2)
            with self.assertRaises(RuntimeError):
                run_tick(
                    state_dir=state_dir,
                    machine="gon-pc",
                    runner=world,
                    notifier=crashing,
                    ao_bin="ao",
                    now=lambda: _utc(9, 0),
                )
            self.assertEqual(crashing.calls, ["primer aviso", "segundo aviso"])

            saved = Ledger.load(state_dir / "state.json")
            self.assertTrue(saved.marks.delivered(first), "el primero ya se entregó")
            self.assertFalse(saved.alerts.queued(first), "y ya no está en la cola")
            self.assertTrue(saved.alerts.queued(second), "el segundo sigue esperando")

            healthy = _Notifier()
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=healthy,
                ao_bin="ao",
                now=lambda: _utc(9, 1),
            )
            self.assertEqual(healthy.calls, ["segundo aviso"], "el primero no se repite")
            after = Ledger.load(state_dir / "state.json")
            self.assertTrue(after.marks.delivered(second))
            self.assertFalse(after.alerts)


if __name__ == "__main__":
    unittest.main()
