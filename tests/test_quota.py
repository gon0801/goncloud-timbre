"""Behavior tests for the provider-stop classifier and the text each kind promises."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
import unittest

from timbre import keys as timbre_keys
from timbre import quota as quota_module
from timbre.models import Foto, SessionSnapshot, TurnSnapshot
from timbre.quota import (
    NO_HOUR_LABEL,
    QUOTA_GRACE,
    ProviderStopKind,
    QuotaBook,
    QuotaWait,
    ack_notice,
    after_probes,
    classify_provider_stop,
    entry_next_check,
    is_quota_error,
    next_check_after_probe,
    probe_interval,
    step,
    supersedes,
)
from timbre.texts import entry_text, format_vancouver_hhmm, probe_summary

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


# The real text of 2026-11-24: reset at 19:04:11 UTC+8, so 11:06:11Z plus the grace.
QUOTA_2411 = (
    'ACP session/prompt: {"code":-32603,"message":"Internal error: Usage limit reached '
    'for 5 hour. Your limit will reset at 2026-11-24 19:04:11"}'
)

STEP_PID = "proj-a"
STEP_T0 = _utc("2026-11-24T09:00:00Z")


def _turn(
    turn_id: str,
    state: str,
    started: str,
    completed: str | None,
    error: str | None = None,
) -> TurnSnapshot:
    return TurnSnapshot(
        id=turn_id,
        state=state,  # type: ignore[arg-type]
        started_at=_utc(started),
        completed_at=_utc(completed) if completed is not None else None,
        error=error,
    )


def _session(
    session_id: str = "w-1",
    role: str = "worker",
    *,
    completed: tuple[TurnSnapshot, ...] = (),
    failed: tuple[TurnSnapshot, ...] = (),
) -> SessionSnapshot:
    return SessionSnapshot(
        id=session_id,
        project_id=STEP_PID,
        role=role,  # type: ignore[arg-type]
        status="idle",
        activity="idle",
        is_terminated=False,
        last_activity_at=STEP_T0,
        updated_at=STEP_T0,
        pr_numbers=(),
        failed_turns=tuple(failed),
        completed_turns=tuple(completed),
    )


def _foto(now: datetime, *sessions: SessionSnapshot) -> Foto:
    return Foto(
        schema_version=1,
        machine="gon-pc",
        ao_version="0.15.3",
        captured_at=now,
        projects=(),
        sessions=tuple(sessions),
        reviews=(),
        open_prs=(),
    )


def _wait(**overrides) -> QuotaWait:
    base = dict(
        since=STEP_T0,
        source_session_id="w-1",
        source_turn_id="turn-q",
        resume_at=None,
        next_check=_utc("2026-11-24T10:15:00Z"),
        seen_turn_ids=["turn-q"],
        kind=ProviderStopKind.UNKNOWN,
    )
    base.update(overrides)
    return QuotaWait(**base)


def _step(
    book: QuotaBook,
    foto: Foto,
    *,
    now: datetime,
    projects: frozenset[str] = frozenset({STEP_PID}),
    lookup=None,
):
    return step(
        book,
        foto,
        projects=projects,
        now=now,
        machine="Gon-PC",
        default_provider=lookup or (lambda pid, role: None),
    )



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


class TestStep(unittest.TestCase):
    """The pure quota machine: what goes in, what comes out, and what never changes."""

    def test_a_balance_after_unknown_upgrades_and_notifies_once_more(self) -> None:
        """A later balance outranks an unknown wait and wakes David one more time."""
        now = _utc("2026-11-24T10:05:00Z")
        book = QuotaBook({STEP_PID: _wait(kind=ProviderStopKind.UNKNOWN)})
        failed = _turn(
            "turn-balance", "failed", "2026-11-24T10:04:00Z", "2026-11-24T10:04:30Z",
            DEEPSEEK_402,
        )
        foto = _foto(now, _session(failed=(failed,)))
        asked: list[tuple[str, str]] = []

        def lookup(pid: str, role: str) -> str | None:
            asked.append((pid, role))
            return "DeepSeek"

        result = _step(book, foto, now=now, lookup=lookup)

        wait = result.book.get(STEP_PID)
        assert wait is not None
        self.assertIs(wait.kind, ProviderStopKind.BALANCE)
        self.assertIsNone(wait.provider)
        self.assertEqual(wait.default_provider, "DeepSeek")
        self.assertIsNone(wait.resume_at)
        # A balance touches the coordinator every 30 minutes.
        self.assertEqual(wait.next_check, _utc("2026-11-24T10:35:00Z"))
        self.assertEqual(asked, [(STEP_PID, "worker")])
        self.assertEqual(result.blocked, frozenset({STEP_PID}))
        self.assertEqual(result.probes, ())

        self.assertEqual([event.name for event in result.events], ["quota_wait_kind", "quota_wait_update"])

        self.assertEqual(len(result.notices), 1)
        notice = result.notices[0]
        self.assertEqual(notice.project_id, STEP_PID)
        # The incident keeps the source turn it started with.
        self.assertEqual(notice.fact_key, timbre_keys.quota_enter(STEP_PID, "turn-q"))
        self.assertIn("Se acabó el saldo en", notice.text)
        self.assertIn("Proveedor por defecto del proyecto: DeepSeek.", notice.text)
        self.assertIn("Recarga saldo", notice.text)
        self.assertNotIn("Vancouver", notice.text)
        # The machine leaves the notice pending: only the caller that delivers it
        # acknowledges it, and only for its own project.
        self.assertTrue(wait.notice_pending)

        # Purity: the book that went in was not touched.
        original = book.get(STEP_PID)
        assert original is not None
        self.assertIs(original.kind, ProviderStopKind.UNKNOWN)
        self.assertFalse(original.notice_pending)
        self.assertEqual(original.seen_turn_ids, ("turn-q",))
        self.assertIsNone(original.default_provider)

    def test_a_new_wait_reports_an_entry_and_an_existing_one_an_update(self) -> None:
        """The dispatcher resets the streak on `quota_wait_enter`, and only on it."""
        now = _utc("2026-11-24T09:05:00Z")
        first = _turn("turn-q", "failed", "2026-11-24T09:00:00Z", "2026-11-24T09:02:00Z", NO_HOUR_QUOTA)
        entered = _step(QuotaBook(), _foto(now, _session(failed=(first,))), now=now)
        self.assertEqual(
            [(event.name, event.fields["project_id"]) for event in entered.events],
            [("quota_wait_enter", STEP_PID)],
        )
        wait = entered.book.get(STEP_PID)
        assert wait is not None
        self.assertIs(wait.kind, ProviderStopKind.UNKNOWN)
        self.assertEqual(wait.next_check, _utc("2026-11-24T09:17:00Z"))

        second = _turn(
            "turn-q2", "failed", "2026-11-24T09:03:00Z", "2026-11-24T09:04:00Z", NO_HOUR_QUOTA
        )
        updated = _step(
            QuotaBook({STEP_PID: _wait()}),
            _foto(now, _session(failed=(first, second))),
            now=now,
        )
        self.assertEqual([event.name for event in updated.events], ["quota_wait_update"])
        self.assertEqual(updated.events[0].fields["turn_id"], "turn-q2")

    def test_a_healthy_turn_closes_the_wait_and_answers_its_turns(self) -> None:
        now = _utc("2026-11-24T09:15:00Z")
        book = QuotaBook(
            {
                STEP_PID: _wait(
                    kind=ProviderStopKind.QUOTA_WITH_TIME,
                    resume_at=_utc("2026-11-24T11:06:11Z"),
                    next_check=_utc("2026-11-24T11:06:11Z"),
                    seen_turn_ids=["turn-z", "turn-q"],
                    source_turn_id="turn-q",
                )
            }
        )
        healthy = _turn("turn-back", "completed", "2026-11-24T09:10:00Z", "2026-11-24T09:12:00Z")
        result = _step(book, _foto(now, _session(completed=(healthy,))), now=now)

        self.assertTrue(result.book.is_empty())
        self.assertEqual(result.book.answered_for(STEP_PID), frozenset({"turn-q", "turn-z"}))
        # The answered turns a completion retires are written sorted, as the old
        # in-place machine did.
        self.assertEqual(result.book.to_answered(), {STEP_PID: ["turn-q", "turn-z"]})
        self.assertEqual(
            [(event.name, event.fields["turn_id"]) for event in result.events],
            [("quota_wait_exit", "turn-back")],
        )
        self.assertEqual(result.blocked, frozenset())

    def test_answered_order_survives_for_a_project_the_machine_did_not_touch(self) -> None:
        now = _utc("2026-11-24T09:15:00Z")
        book = QuotaBook(
            {STEP_PID: _wait()},
            {STEP_PID: ["turn-9"], "proj-b": ["turn-2", "turn-1"]},
        )
        result = _step(book, _foto(now), now=now)

        # Neither project had a healthy turn this tick, so nothing is re-sorted: the
        # state file's order goes back exactly as it came.
        self.assertEqual(
            result.book.to_answered(),
            {STEP_PID: ["turn-9"], "proj-b": ["turn-2", "turn-1"]},
        )
        original = book.to_answered()
        self.assertEqual(original, {STEP_PID: ["turn-9"], "proj-b": ["turn-2", "turn-1"]})

    def test_a_new_hour_visible_later_is_adopted_without_a_new_kind(self) -> None:
        now = _utc("2026-11-24T10:05:00Z")
        book = QuotaBook(
            {
                STEP_PID: _wait(
                    kind=ProviderStopKind.QUOTA_WITH_TIME,
                    resume_at=None,
                    next_check=_utc("2026-11-24T10:15:00Z"),
                )
            }
        )
        failed = _turn(
            "turn-hour", "failed", "2026-11-24T10:04:00Z", "2026-11-24T10:04:30Z", QUOTA_2411
        )
        result = _step(book, _foto(now, _session(failed=(failed,))), now=now)

        wait = result.book.get(STEP_PID)
        assert wait is not None
        self.assertIs(wait.kind, ProviderStopKind.QUOTA_WITH_TIME)
        self.assertEqual(wait.resume_at, _utc("2026-11-24T11:06:11Z"))
        self.assertEqual(wait.next_check, _utc("2026-11-24T11:06:11Z"))
        self.assertEqual(wait.resume_source, (_utc("2026-11-24T10:04:30Z"), "turn-hour"))
        updates = [event for event in result.events if event.name == "quota_wait_update"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].fields["resume_at"], "2026-11-24T11:06:11Z")
        self.assertEqual(updates[0].fields["tz"], "UTC+8")

    def test_a_later_failure_that_knows_less_never_downgrades_the_wait(self) -> None:
        now = _utc("2026-11-24T10:05:00Z")
        book = QuotaBook(
            {
                STEP_PID: _wait(
                    kind=ProviderStopKind.QUOTA_WITH_TIME,
                    resume_at=_utc("2026-11-24T11:06:11Z"),
                    next_check=_utc("2026-11-24T11:06:11Z"),
                    probe_seq=1,
                )
            }
        )
        failed = _turn(
            "turn-nohour", "failed", "2026-11-24T10:04:00Z", "2026-11-24T10:04:30Z",
            "Usage limit reached for 5 hour.",
        )
        result = _step(book, _foto(now, _session(failed=(failed,))), now=now)

        wait = result.book.get(STEP_PID)
        assert wait is not None
        self.assertIs(wait.kind, ProviderStopKind.QUOTA_WITH_TIME)
        self.assertEqual(wait.resume_at, _utc("2026-11-24T11:06:11Z"))
        # The deadline measured from the last probe stays where it was.
        self.assertEqual(wait.next_check, _utc("2026-11-24T11:06:11Z"))
        self.assertEqual(result.notices, ())
        self.assertEqual([event.name for event in result.events], ["quota_wait_update"])

    def test_a_due_wait_with_a_live_orchestrator_returns_one_probe(self) -> None:
        now = _utc("2026-11-24T10:05:00Z")
        book = QuotaBook({STEP_PID: _wait(next_check=_utc("2026-11-24T10:00:00Z"))})
        orch = _session("orch-a", "orchestrator")
        result = _step(book, _foto(now, orch), now=now)

        self.assertEqual(result.blocked, frozenset({STEP_PID}))
        self.assertEqual(len(result.probes), 1)
        probe = result.probes[0]
        self.assertEqual(probe.kind, "Q_quota_back")
        self.assertEqual(probe.project_id, STEP_PID)
        self.assertEqual(probe.target, "orchestrator")
        self.assertEqual(probe.orchestrator_id, "orch-a")
        self.assertEqual(probe.fact_key, timbre_keys.quota_probe(STEP_PID, "turn-q", 0))
        self.assertEqual(probe.detected_at, now)
        self.assertEqual(
            probe.summary,
            "prueba si el proveedor ya responde. Revisa los trabajadores con turno "
            "fallido y reanúdalos con ao send, sin cambiar de modelo; luego sigue el plan.",
        )
        self.assertEqual(result.notices, ())

    def test_a_due_wait_without_a_live_orchestrator_sends_nothing(self) -> None:
        now = _utc("2026-11-24T10:05:00Z")
        book = QuotaBook({STEP_PID: _wait(next_check=_utc("2026-11-24T10:00:00Z"))})
        result = _step(book, _foto(now), now=now)
        self.assertEqual(result.blocked, frozenset({STEP_PID}))
        self.assertEqual(result.probes, ())
        self.assertEqual(result.notices, ())

    def test_a_project_outside_the_scope_keeps_its_wait_untouched(self) -> None:
        now = _utc("2026-11-24T10:05:00Z")
        failing = _turn("turn-other", "failed", "2026-11-24T10:04:00Z", "2026-11-24T10:04:30Z", QUOTA_2411)
        book = QuotaBook({STEP_PID: _wait(next_check=_utc("2026-11-24T10:00:00Z"))})
        result = _step(
            book,
            _foto(now, _session(failed=(failing,), completed=())),
            now=now,
            projects=frozenset({"another-project"}),
        )
        untouched = result.book.get(STEP_PID)
        assert untouched is not None
        self.assertIs(untouched.kind, ProviderStopKind.UNKNOWN)
        self.assertEqual(untouched.seen_turn_ids, ("turn-q",))
        self.assertEqual(result.blocked, frozenset())
        self.assertEqual(result.events, ())
        self.assertEqual(result.notices, ())
        self.assertEqual(result.probes, ())


class TestAfterProbes(unittest.TestCase):
    def test_a_delivered_probe_moves_and_an_undelivered_one_stays(self) -> None:
        now = _utc("2026-11-24T10:20:00Z")
        book = QuotaBook(
            {
                STEP_PID: _wait(next_check=_utc("2026-11-24T10:15:00Z")),
                "proj-b": _wait(source_turn_id="turn-o"),
            }
        )
        delivered = {timbre_keys.quota_probe(STEP_PID, "turn-q", 0)}
        new_book, events = after_probes(
            book,
            delivered=lambda key: key in delivered,
            projects=frozenset({STEP_PID, "proj-b"}),
            now=now,
        )

        moved = new_book.get(STEP_PID)
        assert moved is not None
        self.assertEqual(moved.probe_seq, 1)
        self.assertEqual(moved.next_check, _utc("2026-11-24T10:35:00Z"))
        stayed = new_book.get("proj-b")
        assert stayed is not None
        self.assertEqual(stayed.probe_seq, 0)
        self.assertEqual(stayed.next_check, _utc("2026-11-24T10:15:00Z"))
        self.assertEqual([event.name for event in events], ["quota_wait_probe_sent"])
        self.assertEqual(
            dict(events[0].fields),
            {
                "project_id": STEP_PID,
                "turn_id": "turn-q",
                "probe_seq": 1,
                "next_check": "2026-11-24T10:35:00Z",
            },
        )
        self.assertEqual(events[0].to_dict(now)["ts"], "2026-11-24T10:20:00Z")

        # Purity: the received book keeps its own probe and deadline.
        original = book.get(STEP_PID)
        assert original is not None
        self.assertEqual(original.probe_seq, 0)
        self.assertEqual(original.next_check, _utc("2026-11-24T10:15:00Z"))

    def test_a_project_outside_the_scope_is_never_advanced(self) -> None:
        now = _utc("2026-11-24T10:20:00Z")
        book = QuotaBook({STEP_PID: _wait(next_check=_utc("2026-11-24T10:15:00Z"))})
        new_book, events = after_probes(
            book,
            delivered=lambda key: True,
            projects=frozenset({"another-project"}),
            now=now,
        )
        untouched = new_book.get(STEP_PID)
        assert untouched is not None
        self.assertEqual(untouched.probe_seq, 0)
        self.assertEqual(events, ())


class TestAckNotice(unittest.TestCase):
    def test_one_acknowledgment_never_touches_the_other_pending_wait(self) -> None:
        book = QuotaBook(
            {
                STEP_PID: _wait(notice_pending=True),
                "proj-b": _wait(notice_pending=True),
            },
            {"proj-b": ["turn-2", "turn-1"]},
        )
        acked = ack_notice(book, STEP_PID)

        self.assertFalse(acked.get(STEP_PID).notice_pending)
        self.assertTrue(acked.get("proj-b").notice_pending)
        self.assertEqual(acked.to_answered(), {"proj-b": ["turn-2", "turn-1"]})

        # Purity: the received book keeps both waits pending.
        self.assertTrue(book.get(STEP_PID).notice_pending)
        self.assertTrue(book.get("proj-b").notice_pending)

    def test_acknowledging_an_unknown_project_changes_nothing(self) -> None:
        book = QuotaBook({STEP_PID: _wait(notice_pending=True)})
        acked = ack_notice(book, "nobody")
        self.assertTrue(acked.get(STEP_PID).notice_pending)


class TestTheQuotaWaitRoundTrip(unittest.TestCase):
    def _wait(self) -> QuotaWait:
        return QuotaWait(
            since=datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc),
            source_session_id="sess-1",
            source_turn_id="turn-1",
            resume_at=datetime(2026, 11, 24, 11, 0, tzinfo=timezone.utc),
            next_check=datetime(2026, 11, 24, 11, 0, tzinfo=timezone.utc),
            seen_turn_ids=["turn-1", "turn-2"],
            probe_seq=3,
            resume_source=(
                datetime(2026, 11, 24, 10, 4, 30, tzinfo=timezone.utc),
                "turn-hour",
            ),
            notice_pending=True,
            kind=ProviderStopKind.BALANCE,
            provider="DeepSeek",
            default_provider="OpenCode",
        )

    def test_a_full_wait_returns_identical(self) -> None:
        wait = self._wait()

        payload = wait.to_dict()

        self.assertEqual(
            list(payload),
            [
                "since",
                "source_session_id",
                "source_turn_id",
                "resume_at",
                "next_check",
                "seen_turn_ids",
                "probe_seq",
                "resume_source",
                "notice_pending",
                "kind",
                "provider",
                "default_provider",
            ],
        )
        self.assertEqual(QuotaWait.from_dict(payload), wait)
        self.assertEqual(QuotaWait.from_dict(payload).to_dict(), payload)

    def test_a_legacy_wait_with_an_hour_reads_as_quota_with_time(self) -> None:
        payload = {
            "since": "2026-11-24T10:00:00Z",
            "source_session_id": "sess-1",
            "source_turn_id": "turn-1",
            "resume_at": "2026-11-24T11:00:00Z",
            "next_check": "2026-11-24T11:00:00Z",
        }

        wait = QuotaWait.from_dict(payload)

        self.assertEqual(wait.kind, ProviderStopKind.QUOTA_WITH_TIME)
        self.assertEqual(wait.seen_turn_ids, ("turn-1",))
        self.assertFalse(wait.notice_pending)

    def test_a_legacy_wait_without_an_hour_reads_as_unknown(self) -> None:
        payload = {
            "since": "2026-11-24T10:00:00Z",
            "source_session_id": "sess-1",
            "source_turn_id": "turn-1",
            "next_check": "2026-11-24T10:15:00Z",
        }

        wait = QuotaWait.from_dict(payload)

        self.assertEqual(wait.kind, ProviderStopKind.UNKNOWN)
        self.assertIsNone(wait.resume_at)

    def test_a_wait_without_its_dates_is_unreadable(self) -> None:
        self.assertIsNone(QuotaWait.from_dict({"source_turn_id": "turn-1"}))
        self.assertIsNone(
            QuotaWait.from_dict(
                {"since": "no-es-fecha", "next_check": "2026-11-24T10:15:00Z"}
            )
        )

    def test_a_bad_resume_source_degrades_to_none_and_keeps_the_wait(self) -> None:
        payload = {
            "since": "2026-11-24T10:00:00Z",
            "source_turn_id": "turn-1",
            "next_check": "2026-11-24T10:15:00Z",
            "resume_source": ["no-es-fecha", "turn-hour"],
        }

        wait = QuotaWait.from_dict(payload)

        self.assertIsNotNone(wait)
        self.assertIsNone(wait.resume_source)


class TestTheQuotaWaitIsImmutable(unittest.TestCase):
    def test_a_wait_read_from_state_is_frozen_and_keeps_a_tuple(self) -> None:
        wait = QuotaWait.from_dict(
            {
                "since": "2026-11-24T10:00:00Z",
                "source_session_id": "sess-1",
                "source_turn_id": "turn-1",
                "next_check": "2026-11-24T10:15:00Z",
                "seen_turn_ids": ["turn-1", "turn-2"],
            }
        )
        assert wait is not None
        self.assertIsInstance(wait.seen_turn_ids, tuple)
        self.assertEqual(wait.seen_turn_ids, ("turn-1", "turn-2"))
        with self.assertRaises(FrozenInstanceError):
            wait.kind = ProviderStopKind.BALANCE  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            wait.seen_turn_ids = ()  # type: ignore[misc]

    def test_a_wait_built_from_a_list_keeps_a_tuple_and_the_saved_shape(self) -> None:
        wait = _wait(seen_turn_ids=["turn-q", "turn-r"])
        self.assertIsInstance(wait.seen_turn_ids, tuple)
        self.assertEqual(wait.seen_turn_ids, ("turn-q", "turn-r"))
        # The persisted shape stays the list production already stores on disk.
        self.assertEqual(wait.to_dict()["seen_turn_ids"], ["turn-q", "turn-r"])


class TestTheMachineNeverMutatesItsInput(unittest.TestCase):
    def test_step_after_probes_and_ack_notice_leave_the_received_book_alone(self) -> None:
        now = _utc("2026-11-24T10:05:00Z")
        failed = _turn(
            "turn-new", "failed", "2026-11-24T10:04:00Z", "2026-11-24T10:04:30Z", QUOTA_2411
        )
        book = QuotaBook(
            {STEP_PID: _wait(next_check=_utc("2026-11-24T10:00:00Z"), notice_pending=True)}
        )
        received = book.get(STEP_PID)
        assert received is not None

        stepped = _step(book, _foto(now, _session(failed=(failed,))), now=now)

        # The map is a shallow copy and the waits are frozen: the book that went in
        # comes back exactly as it was, and the new one is a different value.
        self.assertIs(book.get(STEP_PID), received)
        self.assertEqual(received.kind, ProviderStopKind.UNKNOWN)
        self.assertEqual(received.seen_turn_ids, ("turn-q",))
        self.assertEqual(received.next_check, _utc("2026-11-24T10:00:00Z"))
        returned = stepped.book.get(STEP_PID)
        assert returned is not None
        self.assertIsNot(returned, received)
        self.assertIsInstance(returned.seen_turn_ids, tuple)
        self.assertEqual(returned.seen_turn_ids, ("turn-q", "turn-new"))
        self.assertEqual(returned.resume_at, _utc("2026-11-24T11:06:11Z"))
        with self.assertRaises(AttributeError):
            returned.seen_turn_ids.append("turn-elsewhere")  # type: ignore[attr-defined]

        probed, _ = after_probes(
            book, delivered=lambda key: True, projects=frozenset({STEP_PID}), now=now
        )
        self.assertIs(book.get(STEP_PID), received)
        self.assertEqual(received.probe_seq, 0)
        probed_wait = probed.get(STEP_PID)
        assert probed_wait is not None
        self.assertEqual(probed_wait.probe_seq, 1)

        acked = ack_notice(book, STEP_PID)
        self.assertIs(book.get(STEP_PID), received)
        self.assertTrue(received.notice_pending)
        acked_wait = acked.get(STEP_PID)
        assert acked_wait is not None
        self.assertFalse(acked_wait.notice_pending)

    def test_the_hand_copy_helper_is_gone(self) -> None:
        self.assertFalse(
            hasattr(quota_module, "_copy_wait"),
            "the shallow map copy plus frozen waits replaced the hand copy",
        )


if __name__ == "__main__":
    unittest.main()
