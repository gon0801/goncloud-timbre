"""Every `fact_key` format, pinned with a literal.

A key that changes format resends every alert already delivered under the old one,
so each function in `timbre/keys.py` is fixed here against a key taken from the
redacted production states in `tests/fixtures/state/`. The two formats no fixture
holds today (the probe with its sequence number and the escalation) are pinned
against the literal the code produced at `64a09f4`.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import unittest

from timbre import keys
from timbre.models import (
    SessionSnapshot,
    parse_utc_timestamp,
)

ROOT = Path(__file__).resolve().parents[1]
STATE_FIXTURES = ROOT / "tests" / "fixtures" / "state"


def _ts(raw: str) -> datetime:
    return parse_utc_timestamp(raw)


def _session(session_id: str, activity: str, detail: str | None = None) -> SessionSnapshot:
    return SessionSnapshot(
        id=session_id,
        project_id="proj-1",
        role="worker",
        status="working",
        activity=activity,  # type: ignore[arg-type]
        is_terminated=False,
        last_activity_at=_ts("2026-11-23T00:00:00Z"),
        updated_at=_ts("2026-11-23T00:00:00Z"),
        pr_numbers=(),
        activity_detail=detail,
    )


def _fixture_keys() -> dict[str, dict]:
    found: dict[str, dict] = {}
    for machine in ("mac", "mini", "pc"):
        state = json.loads((STATE_FIXTURES / machine / "state.json").read_text(encoding="utf-8"))
        found.update(state["sent_keys"])
    return found


class TestEveryKeyFormat(unittest.TestCase):
    def test_each_function_builds_the_literal_production_key(self) -> None:
        cases = [
            (keys.f1("proj-4", "sess-49", _ts("2026-11-23T00:33:42.443499Z")),
             "f1:proj-4:sess-49:2026-11-23T00:33:42.443499Z"),
            (keys.f1("proj-4", "sess-49", "2026-11-23T00:33:42.443499Z"),
             "f1:proj-4:sess-49:2026-11-23T00:33:42.443499Z"),
            (keys.f2a("proj-5", 1, "sha-8"), "f2a:proj-5:pr1:sha-8"),
            (keys.f2b("proj-4", 738, "sha-1", "passing"), "f2b:proj-4:pr738:sha-1:passing"),
            (keys.f3a("proj-4", 831, "run-4"), "f3a:proj-4:pr831:run-4"),
            (keys.f3b("proj-4", 814, "run-1"), "f3b:proj-4:pr814:run-1"),
            (keys.f4("proj-4", "sess-38", _ts("2026-11-23T03:36:26.984062Z")),
             "f4:proj-4:sess-38:2026-11-23T03:36:26.984062Z"),
            (keys.f5("proj-3", _ts("2026-11-24T20:37:38.798829Z"), 0, to_orch=False),
             "f5:proj-3:2026-11-24T20:37:38.798829Z:0"),
            (keys.f5("proj-2", _ts("2026-11-25T08:35:53.674019Z"), 0, to_orch=True),
             "f5o:proj-2:2026-11-25T08:35:53.674019Z:0"),
            (keys.f6("proj-2", "sess-43", _ts("2026-11-24T13:38:05Z")),
             "f6:proj-2:sess-43:2026-11-24T13:38:05Z"),
            (keys.f7("proj-2", "sess-62", "turn-10"), "f7:proj-2:sess-62:turn-10"),
            (keys.f8("proj-3", "sess-15", "rpt-1"), "f8:proj-3:sess-15:rpt-1"),
            (keys.f9("proj-3", "sess-15"), "f9:proj-3:sess-15"),
            (keys.f10("proj-3", "sess-15", "turn-1"), "f10:proj-3:sess-15:turn-1"),
            (keys.f11("proj-10", "sess-1", "id-4"), "f11:proj-10:sess-1:id-4"),
            (keys.f12("proj-3", "sess-15", _ts("2027-01-01T23:26:00Z")), "f12:proj-3:sess-15:2027-01-01T23:26:00Z"),
            (keys.quota_enter("proj-3", "turn-1"), "quota_enter:proj-3:turn-1"),
            (keys.quota_probe("proj-a", "quota", 0), "qback:proj-a:quota:0"),
            (keys.nonstandard("machine-mac", _session("sess-57", "waiting_input")),
             "nonstd:machine-mac:sess-57:waiting_input"),
            (keys.nonstandard("machine-mac", _session("sess-58", "unknown", "paused")),
             "nonstd:machine-mac:sess-58:unknown:paused"),
            (keys.nonstandard("machine-mac", _session("sess-59", "unknown")),
             "nonstd:machine-mac:sess-59:unknown:unknown"),
            (keys.escalation("proj-4", _ts("2026-11-23T00:59:02.535381Z")),
             "escalate_unresponsive:proj-4:2026-11-23T00:59:02.535381Z"),
            (keys.drift("machine-pc", "0.15.3", "ao project ls --json"),
             "cli_drift:machine-pc:0.15.3:ao project ls --json"),
            (keys.unreadable("machine-pc", "proj-2", _ts("2026-11-29T10:00:00Z")),
             "unreadable:machine-pc:proj-2:2026-11-29T10:00:00Z"),
            (keys.remigrated_v1("machine-pc", "unreadable"),
             "remigrated_v1:machine-pc:da3c01050b1f352b"),
        ]
        for built, literal in cases:
            with self.subTest(literal=literal):
                self.assertEqual(built, literal)

    def test_the_client_message_id_is_the_one_stored_in_production(self) -> None:
        stored = _fixture_keys()
        self.assertEqual(keys.client_message_id("f2b:proj-4:pr738:sha-1:passing"), "048ce1468fc92bf838370955")
        self.assertEqual(stored["f2b:proj-4:pr738:sha-1:passing"]["client_message_id"], "048ce1468fc92bf838370955")
        self.assertEqual(keys.client_message_id("f9:proj-3:sess-15"), "1b9375c7006a39da2e7441b4")

    def test_decide_still_exports_the_same_client_message_id(self) -> None:
        from timbre.decide import fact_client_message_id

        self.assertIs(fact_client_message_id, keys.client_message_id)


_TS = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z"
_ID = r"[^:]+"
# Each current format, parsed back into the arguments its function takes.
_PARSERS = [
    (rf"^f1:({_ID}):({_ID}):({_TS})$", lambda p, s, t: keys.f1(p, s, _ts(t))),
    (rf"^f2a:({_ID}):pr(\d+):({_ID})$", lambda p, n, h: keys.f2a(p, int(n), h)),
    (rf"^f2b:({_ID}):pr(\d+):({_ID}):(passing|failing)$", lambda p, n, h, c: keys.f2b(p, int(n), h, c)),
    (rf"^f3a:({_ID}):pr(\d+):({_ID})$", lambda p, n, r: keys.f3a(p, int(n), r)),
    (rf"^f3b:({_ID}):pr(\d+):({_ID})$", lambda p, n, r: keys.f3b(p, int(n), r)),
    (rf"^f4:({_ID}):({_ID}):({_TS})$", lambda p, o, t: keys.f4(p, o, _ts(t))),
    (rf"^f5:({_ID}):({_TS}):(\d+)$", lambda p, t, b: keys.f5(p, _ts(t), int(b), to_orch=False)),
    (rf"^f5o:({_ID}):({_TS}):(\d+)$", lambda p, t, b: keys.f5(p, _ts(t), int(b), to_orch=True)),
    (rf"^f6:({_ID}):({_ID}):({_TS})$", lambda p, s, t: keys.f6(p, s, _ts(t))),
    (rf"^f7:({_ID}):({_ID}):({_ID})$", keys.f7),
    (rf"^f8:({_ID}):({_ID}):({_ID})$", keys.f8),
    (rf"^f9:({_ID}):({_ID})$", keys.f9),
    (rf"^f10:({_ID}):({_ID}):({_ID})$", keys.f10),
    (rf"^f11:({_ID}):({_ID}):({_ID})$", keys.f11),
    (rf"^f12:({_ID}):({_ID}):({_TS})$", lambda p, s, t: keys.f12(p, s, _ts(t))),
    (rf"^quota_enter:({_ID}):({_ID})$", keys.quota_enter),
    (rf"^qback:({_ID}):({_ID}):(\d+)$", lambda p, t, n: keys.quota_probe(p, t, int(n))),
    (rf"^escalate_unresponsive:({_ID}):({_TS})$", lambda p, t: keys.escalation(p, _ts(t))),
    (r"^cli_drift:([^:]+):([^:]+):(.+)$", keys.drift),
    (rf"^nonstd:({_ID}):({_ID}):waiting_input$", lambda m, s: keys.nonstandard(m, _session(s, "waiting_input"))),
]
# Formats the code no longer produces; the state still holds them and they must load.
_LEGACY = re.compile(r"^(escalate_cap|rate_cap):|^qback:[^:]+:[^:]+$|^f5:[^:]+:" + _TS + "$")


class TestTheProductionKeysRebuild(unittest.TestCase):
    def test_every_current_key_in_the_three_states_rebuilds_byte_for_byte(self) -> None:
        rebuilt = 0
        for key in sorted(_fixture_keys()):
            if _LEGACY.search(key):
                continue
            matches = [(rx, fn) for rx, fn in _PARSERS if re.match(rx, key)]
            with self.subTest(key=key):
                self.assertEqual(len(matches), 1, f"no single format for {key!r}")
                rx, fn = matches[0]
                self.assertEqual(fn(*re.match(rx, key).groups()), key)
                rebuilt += 1
        self.assertGreater(rebuilt, 400)


if __name__ == "__main__":
    unittest.main()
