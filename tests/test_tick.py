"""The David queue by phases, and the telegrams a tick delivers through `run_tick`.

A queued Telegram is retried in the phase its kind belongs to: `EARLY` before AO is
read, `AFTER_FOTO` once a live coordinator is known, `AFTER_QUOTA` after the provider
machines ran. These tests drive the real entry point (`run_tick`) with alerts queued
in all three phases and assert the exact order of the Telegrams and the discards.
"""

from __future__ import annotations

from datetime import datetime
import io
from pathlib import Path
import tempfile
import unittest

from timbre import keys as timbre_keys
from timbre import run_tick
from timbre.cli import main
from timbre.ledger import (
    AlertPhase,
    Ledger,
    QueuedAlert,
    WakeCheck,
    _phase_of,
)
from timbre.store import SilenceStore

from support import _utc
from support.ao_world import (
    AoWorld,
    WorldPr,
    WorldProject,
    WorldSession,
)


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
        return _utc(2026, 11, 24, hour, minute, second)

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
            (_phase_of("quota_wait"), _phase_of("F5_stalled_2h")),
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
        from timbre.guard import NotifyResult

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
                        queued_at=_utc(2026, 11, 24, 8, 50),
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
                    now=lambda: _utc(2026, 11, 24, 9, 0),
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
                now=lambda: _utc(2026, 11, 24, 9, 1),
            )
            self.assertEqual(healthy.calls, ["segundo aviso"], "el primero no se repite")
            after = Ledger.load(state_dir / "state.json")
            self.assertTrue(after.marks.delivered(second))
            self.assertFalse(after.alerts)


class TestAF2bSurvivesASilence(unittest.TestCase):
    """PR-F2b (§11 #5): an F2b edge outlives a silence or an escalation, like F9's and F7's.

    The PR is pending on the first tick; its CI finishes while the project is silenced
    (or in the very tick that escalates the project). Removing the silence brings it
    back as news, one `f2b:` notice with the same head and CI state, and it sounds once.
    """

    SHA = "sha-13"
    KEY = "f2b:proj-a:pr13:sha-13:passing"

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name)
        self.world = AoWorld()
        self.world.projects["proj-a"] = WorldProject(
            id="proj-a", repo="https://github.com/owner/repo-1"
        )
        self.world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 24, 9, 0)),
            updated_at=_stamp(_utc(2026, 11, 24, 9, 0)),
        )
        # Settled (idle for 180 s, older than the coordinator) so F1 stays quiet and
        # F2b does not wait for a worker that could still push.
        self.world.sessions["w-a"] = WorldSession(
            id="w-a",
            project_id="proj-a",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 24, 8, 57)),
            updated_at=_stamp(_utc(2026, 11, 24, 8, 58)),
            prs=[13],
        )
        self.world.prs.append(
            WorldPr(
                repo="owner/repo-1",
                number=13,
                head_sha=self.SHA,
                ci="pending",
                updated_at=_stamp(_utc(2026, 11, 24, 8, 57)),
            )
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

    def silence(self, *argv: str) -> None:
        code = main([*argv, "--state-dir", str(self.state_dir)], stdout=io.StringIO())
        self.assertEqual(code, 0, f"timbre {' '.join(argv)} had to succeed")

    def finish_ci(self, at: datetime) -> None:
        pr = self.world.prs[0]
        pr.ci, pr.updated_at = "passing", _stamp(at)

    def streak(self, count: int) -> None:
        """The coordinator already ignored `count` notices of the project."""
        ledger = Ledger.load(self.state_dir / "state.json")
        for _ in range(count):
            ledger.attention.note_sent(
                "proj-a", WakeCheck(orch_id=None, fact_key=None, sent_at=None)
            )
        ledger.save(self.state_dir / "state.json")

    def assert_one_f2b_send(self) -> None:
        self.assertEqual(len(self.world.sends), 1, f"sends: {self.world.sends}")
        argv = self.world.sends[0]
        self.assertEqual(argv[argv.index("--session") + 1], "orch-a")
        self.assertEqual(
            argv[argv.index("--client-message-id") + 1],
            timbre_keys.client_message_id(self.KEY),
        )
        self.assertIn(
            "[TIMBRE] F2_ci_done (proj-a): PR #13 en sha-13: CI terminó con éxito",
            argv[argv.index("--message") + 1],
        )
        self.assertTrue(Ledger.load(self.state_dir / "state.json").marks.delivered(self.KEY))

    def test_a_ci_done_during_silence_sounds_after_silence_rm(self) -> None:
        self.tick(_utc(2026, 11, 24, 9, 0))  # The PR is pending: the baseline adopts it.
        self.silence("silence", "add", "proj-a", "--reason", "manual")
        self.finish_ci(_utc(2026, 11, 24, 9, 2))
        self.tick(_utc(2026, 11, 24, 9, 2))
        self.assertEqual(self.world.sends, [], "un proyecto silenciado no despierta al coordinador")

        self.silence("silence", "rm", "proj-a")
        self.tick(_utc(2026, 11, 24, 9, 4))
        self.assert_one_f2b_send()

        self.tick(_utc(2026, 11, 24, 9, 6))  # Once per episode: the same edge never sounds twice.
        self.assertEqual(len(self.world.sends), 1)

    def test_a_ci_done_in_the_escalation_tick_sounds_after_silence_rm(self) -> None:
        self.tick(_utc(2026, 11, 24, 9, 0))  # The PR is pending: the baseline adopts it.
        self.streak(2)
        self.finish_ci(_utc(2026, 11, 24, 9, 2))
        report = self.tick(_utc(2026, 11, 24, 9, 2))
        self.assertEqual(self.world.sends, [], "la escalada silencia el tick, no lo entrega")
        self.assertIn("escalated_unresponsive", [a["event"] for a in report.actions])
        self.assertEqual(len(self.world.telegrams), 1)
        self.assertTrue(
            SilenceStore.load(self.state_dir / "silence.json").is_silenced("proj-a"),
            "la escalada deja el proyecto en silencio",
        )

        self.silence("silence", "rm", "proj-a")
        self.tick(_utc(2026, 11, 24, 9, 4))
        self.assert_one_f2b_send()


if __name__ == "__main__":
    unittest.main()
