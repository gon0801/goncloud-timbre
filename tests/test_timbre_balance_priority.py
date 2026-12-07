"""A balance outranks an hour even when both are seen in the same tick."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

from timbre.ledger import Ledger
from timbre.quota import ProviderStopKind
from timbre.tick import run_tick

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.timbre_fixtures import (  # noqa: E402
    BALANCE_ERROR_1745,
    QUOTA_ERROR_2411,
    FakeAoWorld,
    FakeNotifier,
    _make_ao_session_json,
    _turn,
    _utc,
)


class TestTheBalanceWinsInsideOneTick(unittest.TestCase):
    def test_an_older_balance_outranks_a_newer_quota_hour_in_the_same_tick(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            balance_at = _utc(2026, 11, 24, 9, 50, 0)
            quota_at = _utc(2026, 11, 24, 9, 55, 0)
            world = FakeAoWorld(
                projects=[{"id": "proj-saldo", "repo": None}],
                sessions=[
                    _make_ao_session_json(
                        session_id="orch-saldo",
                        project_id="proj-saldo",
                        role="orchestrator",
                        activity="idle",
                        last_activity_at=_utc(2026, 11, 24, 9, 40, 0),
                    ),
                    _make_ao_session_json(
                        session_id="w-balance",
                        project_id="proj-saldo",
                        role="worker",
                        activity="idle",
                        last_activity_at=balance_at,
                    ),
                    _make_ao_session_json(
                        session_id="w-quota",
                        project_id="proj-saldo",
                        role="worker",
                        activity="idle",
                        last_activity_at=quota_at,
                    ),
                ],
                turns_by_session={
                    "w-balance": [
                        _turn(
                            "turn-balance",
                            "failed",
                            _utc(2026, 11, 24, 9, 49, 30),
                            balance_at,
                            BALANCE_ERROR_1745,
                        )
                    ],
                    "w-quota": [
                        _turn(
                            "turn-quota",
                            "failed",
                            _utc(2026, 11, 24, 9, 54, 30),
                            quota_at,
                            QUOTA_ERROR_2411,
                        )
                    ],
                },
            )
            notifier = FakeNotifier()
            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 9, 56, 1),
            )

            provider_notices = [m for m in notifier.messages if "Se acabó" in m]
            self.assertEqual(len(provider_notices), 1, notifier.messages)
            notice = provider_notices[0]
            self.assertIn("Se acabó el saldo en OpenCode para proj-saldo", notice)
            self.assertIn("Recarga saldo; retomo solo cuando haya", notice)
            self.assertNotIn("Se acabó la cuota", notice)
            self.assertNotIn("Retomo solo a las", notice)
            self.assertNotIn("Vancouver", notice)

            wait = Ledger.load(state_dir / "state.json").quota.get("proj-saldo")
            assert wait is not None
            self.assertIs(wait.kind, ProviderStopKind.BALANCE)
            self.assertIsNone(wait.resume_at)
            # The balance touches the coordinator every 30 minutes, counted from the
            # oldest failure; the newer hour never moves that cadence.
            self.assertEqual(wait.next_check, _utc(2026, 11, 24, 10, 20, 0))

            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 10, 19, 59),
            )
            self.assertFalse(
                any("Q_quota_back" in call[-1] for call in world.send_calls),
                world.send_calls,
            )

            run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 10, 20, 1),
            )
            probes = [call[-1] for call in world.send_calls if "Q_quota_back" in call[-1]]
            self.assertEqual(len(probes), 1, world.send_calls)
            self.assertIn("puede que ya haya saldo en OpenCode", probes[0])
            self.assertEqual(
                Ledger.load(state_dir / "state.json").quota.get("proj-saldo").probe_seq,
                1,
            )


if __name__ == "__main__":
    unittest.main()
