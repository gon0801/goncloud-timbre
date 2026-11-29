"""Behavior tests for the provider-stop classifier and the text each kind promises."""

from __future__ import annotations

from datetime import datetime, timezone
import unittest

from timbre.quota import (
    NO_HOUR_LABEL,
    QUOTA_GRACE,
    ProviderStopKind,
    classify_provider_stop,
    entry_next_check,
    entry_text,
    format_vancouver_hhmm,
    is_quota_error,
    next_check_after_probe,
    probe_interval,
    probe_summary,
    supersedes,
)

REAL_2311 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit reached '
    'for 5 hour. Your limit will reset at 2026-11-23 20:26:24","data":'
    '{"providerData":{"errorName":"provider.quota","service":"session"}}}'
)
REAL_1811 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit reached '
    'for 5 hour. Your limit will reset at 2026-11-18 21:56:24"}'
)

# Real text of the failed turn of 2026-11-24T17:45:37Z (project concentrador), read
# from Agent Orchestrator before that session was deleted. The workspace id in the
# billing URL is replaced here; the provider-quota label is exactly as it arrived.
REAL_BALANCE_1745 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Insufficient balance. '
    "This request is pay-as-you-go, billed to OpenCode Models credits. Top up at "
    "https://opencode.ai/console/<workspace>/billing?credits=1. OpenCode Go covers only "
    'requests to the OpenCode Go provider.","data":{"providerData":'
    '{"errorName":"provider.quota","service":"session"}}}'
)

# DeepSeek's own error table lists "402 - Insufficient Balance" for an empty account:
# https://api-docs.deepseek.com/quick_start/error_codes (read 2026-11-24).
DEEPSEEK_402 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: 402 - Insufficient Balance"}'
)

NO_HOUR_QUOTA = 'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit reached for 5 hour."}'


def _utc(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


class TestQuotaParsing(unittest.TestCase):
    def test_real_provider_error_is_quota(self) -> None:
        self.assertTrue(is_quota_error(REAL_2311))
        self.assertTrue(is_quota_error("provider.quota"))
        self.assertFalse(is_quota_error("provider stopped responding: no ACP output for 15m0s"))
        self.assertFalse(is_quota_error(None))

    def test_reset_text_is_utc_plus_8_plus_two_minutes(self) -> None:
        # 20:26:24 UTC+8 = 12:26:24Z; the order asks for a 2 minute grace.
        self.assertEqual(
            classify_provider_stop(REAL_2311, failed_at=_utc("2026-11-23T10:18:17Z")).resume_at,
            _utc("2026-11-23T12:28:24Z"),
        )
        self.assertEqual(
            classify_provider_stop(REAL_1811, failed_at=_utc("2026-11-18T09:29:23Z")).resume_at,
            _utc("2026-11-18T13:58:24Z"),
        )
        self.assertEqual(QUOTA_GRACE.total_seconds(), 120)

    def test_missing_or_stale_reset_text_probes_instead(self) -> None:
        self.assertIsNone(classify_provider_stop("Usage limit reached").resume_at)
        self.assertIsNone(classify_provider_stop(None))
        # A reset before the failure cannot be the return we are waiting for.
        self.assertIsNone(
            classify_provider_stop(
                "Usage limit reached; your limit will reset at 2026-11-23 01:00:00",
                failed_at=_utc("2026-11-23T10:18:17Z"),
            ).resume_at
        )

    def test_vancouver_is_utc_minus_7_after_the_permanent_change(self) -> None:
        self.assertEqual(
            format_vancouver_hhmm(_utc("2026-11-23T12:28:24Z")),
            "05:28",
        )
        self.assertEqual(
            format_vancouver_hhmm(_utc("2026-11-23T10:18:17Z")),
            "03:18",
        )


class TestProviderStopKinds(unittest.TestCase):
    def test_the_real_1745_balance_error_is_balance_not_quota(self) -> None:
        stop = classify_provider_stop(REAL_BALANCE_1745)
        self.assertIsNotNone(stop)
        self.assertIs(stop.kind, ProviderStopKind.BALANCE)
        self.assertIsNone(stop.resume_at)
        self.assertEqual(stop.provider, "OpenCode")
        # The label alone would have read it as quota: that is the bug.
        self.assertIn("provider.quota", REAL_BALANCE_1745)
        self.assertTrue(is_quota_error(REAL_BALANCE_1745))

    def test_deepseek_402_is_balance(self) -> None:
        stop = classify_provider_stop(DEEPSEEK_402)
        self.assertIsNotNone(stop)
        self.assertIs(stop.kind, ProviderStopKind.BALANCE)
        self.assertIsNone(stop.resume_at)
        self.assertIsNone(stop.provider)

    def test_a_quota_error_with_an_hour_keeps_the_hour(self) -> None:
        stop = classify_provider_stop(REAL_2311)
        self.assertIsNotNone(stop)
        self.assertIs(stop.kind, ProviderStopKind.QUOTA_WITH_TIME)
        self.assertEqual(stop.resume_at, _utc("2026-11-23T12:28:24Z"))

    def test_a_quota_error_without_an_hour_is_unknown(self) -> None:
        stop = classify_provider_stop(NO_HOUR_QUOTA)
        self.assertIsNotNone(stop)
        self.assertIs(stop.kind, ProviderStopKind.UNKNOWN)
        self.assertIsNone(stop.resume_at)

    def test_any_other_failure_is_not_a_provider_stop(self) -> None:
        self.assertIsNone(
            classify_provider_stop("provider stopped responding: no ACP output for 15m0s")
        )
        self.assertIsNone(classify_provider_stop("Internal error: 500"))
        self.assertIsNone(classify_provider_stop(None))

    def test_a_later_kind_never_downgrades_the_wait(self) -> None:
        self.assertTrue(supersedes(ProviderStopKind.BALANCE, ProviderStopKind.UNKNOWN))
        self.assertTrue(supersedes(ProviderStopKind.BALANCE, ProviderStopKind.QUOTA_WITH_TIME))
        self.assertTrue(supersedes(ProviderStopKind.QUOTA_WITH_TIME, ProviderStopKind.UNKNOWN))
        self.assertFalse(supersedes(ProviderStopKind.UNKNOWN, ProviderStopKind.QUOTA_WITH_TIME))
        self.assertFalse(supersedes(ProviderStopKind.UNKNOWN, ProviderStopKind.BALANCE))
        self.assertFalse(supersedes(ProviderStopKind.QUOTA_WITH_TIME, ProviderStopKind.BALANCE))
        self.assertFalse(supersedes(ProviderStopKind.BALANCE, ProviderStopKind.BALANCE))

    def test_touch_cadence_is_thirty_minutes_for_balance_and_fifteen_otherwise(self) -> None:
        self.assertEqual(probe_interval(ProviderStopKind.BALANCE).total_seconds(), 1800)
        self.assertEqual(probe_interval(ProviderStopKind.QUOTA_WITH_TIME).total_seconds(), 900)
        self.assertEqual(probe_interval(ProviderStopKind.UNKNOWN).total_seconds(), 900)

        since = _utc("2026-11-24T17:45:37Z")
        self.assertEqual(
            entry_next_check(ProviderStopKind.BALANCE, since, _utc("2026-11-24T17:46:01Z")),
            _utc("2026-11-24T18:15:37Z"),
        )
        self.assertEqual(
            next_check_after_probe(
                ProviderStopKind.BALANCE, _utc("2026-11-24T18:16:01Z"), None
            ),
            _utc("2026-11-24T18:46:01Z"),
        )
        # An hour still ahead is the next touch, whatever the kind's interval.
        self.assertEqual(
            next_check_after_probe(
                ProviderStopKind.QUOTA_WITH_TIME,
                _utc("2026-11-24T08:59:01Z"),
                _utc("2026-11-24T11:06:11Z"),
            ),
            _utc("2026-11-24T11:06:11Z"),
        )


class TestProviderStopTexts(unittest.TestCase):
    def _entry(self, kind: ProviderStopKind, provider: str | None = None) -> str:
        return entry_text(
            kind=kind,
            project_id="concentrador",
            machine_name="Gon-PC",
            provider=provider,
            resume_at=(
                _utc("2026-11-24T11:06:11Z")
                if kind is ProviderStopKind.QUOTA_WITH_TIME
                else None
            ),
            now=_utc("2026-11-24T08:59:01Z"),
        )

    def test_balance_asks_for_a_top_up_and_never_names_an_hour(self) -> None:
        text = self._entry(ProviderStopKind.BALANCE, "OpenCode")
        self.assertIn("Se acabó el saldo en OpenCode para concentrador", text)
        self.assertIn("Recarga saldo; retomo solo cuando haya", text)
        self.assertNotIn("Vancouver", text)
        self.assertNotIn("04:06", text)
        self.assertNotIn("Retomo solo a las", text)

    def test_balance_without_a_known_provider_names_the_project_default_as_context(self) -> None:
        text = entry_text(
            kind=ProviderStopKind.BALANCE,
            project_id="concentrador",
            machine_name="Gon-PC",
            provider=None,
            default_provider="DeepSeek",
            resume_at=None,
            now=_utc("2026-11-24T08:59:01Z"),
        )
        self.assertIn("Se acabó el saldo en concentrador", text)
        self.assertIn("Proveedor por defecto del proyecto: DeepSeek.", text)
        self.assertIn("Recarga saldo; retomo solo cuando haya", text)
        self.assertNotIn("Retomo solo a las", text)

    def test_balance_with_nothing_known_says_nothing_it_cannot_prove(self) -> None:
        text = entry_text(
            kind=ProviderStopKind.BALANCE,
            project_id="concentrador",
            machine_name="Gon-PC",
            provider=None,
            default_provider=None,
            resume_at=None,
            now=_utc("2026-11-24T08:59:01Z"),
        )
        self.assertIn("Se acabó el saldo en concentrador", text)
        self.assertNotIn("por defecto", text)
        self.assertNotIn("DeepSeek", text)

    def test_unknown_says_it_does_not_know_and_probes_every_15_minutes(self) -> None:
        text = self._entry(ProviderStopKind.UNKNOWN)
        self.assertIn("No sé cuándo vuelve; pruebo cada 15 min.", text)
        self.assertNotIn("Retomo solo a las", text)
        self.assertNotIn("Vancouver", text)

    def test_quota_with_an_hour_still_names_the_hour(self) -> None:
        text = self._entry(ProviderStopKind.QUOTA_WITH_TIME)
        self.assertIn("Se acabó la cuota en concentrador", text)
        self.assertIn("Retomo solo a las 04:06 Vancouver", text)

    def test_a_spent_quota_hour_is_not_printed_as_the_next_touch(self) -> None:
        text = entry_text(
            kind=ProviderStopKind.QUOTA_WITH_TIME,
            project_id="concentrador",
            machine_name="Gon-PC",
            provider=None,
            resume_at=_utc("2026-11-24T08:00:00Z"),
            now=_utc("2026-11-24T09:00:00Z"),
        )
        self.assertNotIn("Retomo solo a las", text)
        self.assertIn("No sé cuándo vuelve", text)
        self.assertEqual(NO_HOUR_LABEL, "sin hora")

    def test_probe_tells_the_coordinator_to_resume_without_changing_model(self) -> None:
        summary = probe_summary(ProviderStopKind.BALANCE, "OpenCode")
        self.assertIn("puede que ya haya saldo en OpenCode", summary)
        self.assertIn("reanúdalos con ao send", summary)
        self.assertIn("sin cambiar de modelo", summary)
        self.assertEqual(
            probe_summary(ProviderStopKind.QUOTA_WITH_TIME, None),
            "volvió la cuota. Revisa los trabajadores con turno fallido y "
            "reanúdalos con ao send; luego sigue el plan.",
        )


if __name__ == "__main__":
    unittest.main()
