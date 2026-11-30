"""The v1 shape an emergency rollback reads: `export_v1` and its pieces.

Loading a v1 file lives with `Ledger` (plan §4.3); this module is the way back. It
turns a v2 `Ledger` into the `state.json` v1 and a `last_foto.json` built from the
baseline, keeping the `covered_idle` mirror that PR4 still understands (§4.4).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from timbre import keys
from timbre.baseline import _parse_optional
from timbre.marks import Mark, _spoken_spells
from timbre.models import SCHEMA_VERSION, format_utc_timestamp

if TYPE_CHECKING:  # `ledger.py` imports this module; only the type is needed here
    from timbre.ledger import Ledger


def _legacy_version() -> int:
    """The v1 number, imported here so this module does not import the ledger at load."""
    from timbre.ledger import LEGACY_STATE_VERSION

    return LEGACY_STATE_VERSION


def export_v1(ledger: Ledger) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The v1 file the previous code reads, plus a `last_foto.json` from the baseline."""
    sent: dict[str, Any] = {}
    for key, mark in ledger.marks.items():
        if mark.extra.get("legacy_nonstandard"):
            # The map `notified_nonstandard` is the v1 shape; the mark is only
            # the v2 source of truth.
            continue
        if mark.extra.get("legacy_covered_idle") and mark.status == "sent":
            # The synthetic mark of a top-level `covered_idle` goes back to the
            # map, not into `sent_keys`. An existing pending F1 mark stays.
            continue
        sent[key] = _v1_mark(ledger, key, mark)
    state: dict[str, Any] = {
        "version": _legacy_version(),
        "sent_keys": sent,
        "last_alert_check": ledger.attention.to_checks(),
        "unanswered_streak": ledger.attention.to_streaks(),
        "pending_david_alerts": ledger.alerts.to_list(),
        "quota_wait": ledger.quota.to_waits(),
        "ignored_failed_turns": ledger.quota.to_answered(),
        "notified_nonstandard": _v1_notified_nonstandard(ledger),
        "pending_cuts": {
            key: memo.to_dict() for key, memo in ledger.baseline.cut_items()
        },
        "covered_idle": _v1_covered_idle(ledger),
    }
    if ledger.unreadable_since:
        state["unreadable_since"] = dict(ledger.unreadable_since)
    return state, _v1_last_foto(ledger)

def _v1_notified_nonstandard(ledger: Ledger) -> dict[str, str]:
    notified = dict(ledger.notified_nonstandard)
    for key, mark in ledger.marks.items():
        if mark.sticky and key not in notified:
            notified[key] = (
                format_utc_timestamp(mark.updated_at)
                if mark.updated_at is not None
                else ""
            )
    return notified

def _v1_mark(ledger: Ledger, key: str, mark: Mark) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if mark.status is not None:
        payload["status"] = mark.status
    if mark.updated_at is not None:
        payload["updated_at"] = format_utc_timestamp(mark.updated_at)
    if mark.target is not None:
        payload["target"] = mark.target
    if mark.kind is not None:
        payload["kind"] = mark.kind
    if mark.client_message_id is not None:
        payload["client_message_id"] = mark.client_message_id
    if mark.orch_id is not None:
        payload["orch_id"] = mark.orch_id
    if mark.covered:
        payload["covered"] = list(mark.covered)
    covered_idle = _spoken_spells(mark)
    if covered_idle or mark.status == "pending_send":
        payload["covered_idle"] = covered_idle
    anchor = mark.anchor
    if anchor is None:
        parsed_f9 = keys.parse_f9(key)
        if parsed_f9 is not None:
            anchor = ledger.f1_anchors.get(parsed_f9[1])
    if anchor is not None:
        baseline: dict[str, Any] = {
            "idle_at": anchor.idle_at,
            "orch_last_at": anchor.orch_last_at,
        }
        if anchor.wake_turn_id is not None:
            baseline["wake_turn_id"] = anchor.wake_turn_id
        payload["f1_baseline"] = baseline
    if mark.recover_failures:
        payload["recover_failures"] = mark.recover_failures
    for extra_key, value in mark.extra.items():
        if extra_key in ("legacy_covered_idle", "legacy_nonstandard"):
            continue
        payload.setdefault(extra_key, value)
    return payload

def _v1_covered_idle(ledger: Ledger) -> dict[str, str]:
    covered: dict[str, tuple[datetime | None, str]] = {}
    for key, mark in ledger.marks.items():
        spells: list[tuple[str, str]] = []
        if mark.extra.get("legacy_covered_idle"):
            parsed = keys.parse_f1(key)
            if parsed is not None:
                spells.append((parsed[1], parsed[2]))
        if mark.status == "sent" and mark.spoken_for:
            for fact_key in mark.spoken_for:
                other = keys.parse_f1(fact_key)
                if other is not None:
                    spells.append((other[1], other[2]))
        for session_id, spell in spells:
            stamp = _parse_optional(spell)
            prior = covered.get(session_id)
            if prior is None or (stamp is not None and (prior[0] is None or stamp >= prior[0])):
                covered[session_id] = (stamp, spell)
    return {session_id: spell for session_id, (_, spell) in covered.items()}

def _v1_last_foto(ledger: Ledger) -> dict[str, Any] | None:
    if ledger.baseline.sessions is None and not ledger.baseline.pr_ci:
        return None
    # A stable timestamp: export_v1 has no clock of its own, and two exports of the
    # same ledger must be the same file (the old code only reads ids and CI states).
    stamps = [mark.updated_at for _, mark in ledger.marks.items() if mark.updated_at]
    now = max(stamps) if stamps else datetime(1970, 1, 1, tzinfo=timezone.utc)
    stamp = format_utc_timestamp(now)
    sessions = [
        {
            "id": session_id,
            "project_id": project_id,
            "role": "worker",
            "status": "unknown",
            "activity": "unknown",
            "is_terminated": False,
            "last_activity_at": stamp,
            "updated_at": stamp,
            "pr_numbers": [],
            "last_turn": None,
            "activity_detail": None,
            "progress": None,
            "open_turn": None,
            "failed_turns": [],
            "completed_turns": [],
            "progress_readable": True,
            "progress_covers_turn": True,
        }
        for project_id, session_id in sorted(ledger.baseline.sessions or ())
    ]
    open_prs = [
        {
            "project_id": project_id,
            "number": number,
            "state": "OPEN",
            "head_sha": "",
            "ci_state": ci,
            "updated_at": stamp,
        }
        for (project_id, number), ci in sorted(ledger.baseline.pr_ci.items())
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "machine": "export-v1",
        "ao_version": "",
        "captured_at": stamp,
        "projects": [],
        "sessions": sessions,
        "reviews": [],
        "open_prs": open_prs,
        "gh_errors": [],
        "failed_gh_repos": [],
        "pending_reports": [],
        "reports_error": None,
        "gaps": [],
    }

def covered_idle(ledger: Ledger) -> dict[str, str]:
    """The v1 top-level `covered_idle` map, for `Ledger.to_dict`'s compat mirror."""
    return _v1_covered_idle(ledger)
