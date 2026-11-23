"""Behavior tests for quota error parsing and Vancouver formatting."""

from __future__ import annotations

from datetime import datetime, timezone
import unittest

from timbre.quota import (
    QUOTA_GRACE,
    format_vancouver_hhmm,
    is_quota_error,
    parse_quota_resume,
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
            parse_quota_resume(REAL_2311, failed_at=_utc("2026-11-23T10:18:17Z")),
            _utc("2026-11-23T12:28:24Z"),
        )
        self.assertEqual(
            parse_quota_resume(REAL_1811, failed_at=_utc("2026-11-18T09:29:23Z")),
            _utc("2026-11-18T13:58:24Z"),
        )
        self.assertEqual(QUOTA_GRACE.total_seconds(), 120)

    def test_missing_or_stale_reset_text_probes_instead(self) -> None:
        self.assertIsNone(parse_quota_resume("Usage limit reached", failed_at=None))
        self.assertIsNone(parse_quota_resume(None, failed_at=None))
        # A reset before the failure cannot be the return we are waiting for.
        self.assertIsNone(
            parse_quota_resume(
                "your limit will reset at 2026-11-23 01:00:00",
                failed_at=_utc("2026-11-23T10:18:17Z"),
            )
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


if __name__ == "__main__":
    unittest.main()
