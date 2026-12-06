"""Turn and progress reading of one `ao session get` window.

AO 0.15.3 omits `turns` when the window does not cross a turn boundary; a wider
window retries once. The entries still date the worker's newest output, and an entry
we cannot date must never be read as silence (plan §6.2). `_read_transcript` is the
single entry point `read_foto` calls.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any

from timbre.ao import AoClient, AoError, AoFault
from timbre.models import (
    VALID_TURN_STATES,
    ClosureKind,
    ClosureSignal,
    ProgressSnapshot,
    SessionSnapshot,
    TurnReply,
    TurnSnapshot,
    parse_utc_timestamp,
)

# Measured 2026-11-24: one message or activity expands to several entries, and a
# 20-message window ended exactly on two injected prompts, hiding the worker's last
# command 17 s earlier. 60 covered the whole 119 minute turn. The window is only one
# half of the fix: `progress_covers_turn` says when it did not reach the turn's start.
TURN_TRANSCRIPT_ENTRIES = 60
TURN_TRANSCRIPT_RETRY_ENTRIES = 120
# The provider quota error that carries "reset at" measured 320 characters on
# 2026-11-24. At cap 200 the CLI omitted the middle, which is where the reset time
# lives, so the reader never saw it. Cap 400 keeps the whole error with headroom.
TURN_TRANSCRIPT_CAP = 400
TURN_TRANSCRIPT_FULL_CAP = 0
CLOSURE_MARKER = "CIERRE_ENCARGO:"
REOPEN_MARKER = "REAPERTURA_ENCARGO:"
_TRUNCATED_FIELD_RE = re.compile(r"\[\.\.\. \d+ chars omitted \.\.\.\]")
_OMISSION_RE = re.compile(r"\[\.\.\.\s+\d+\s+chars omitted\b")
_PLACEHOLDER_SUMMARY_RE = re.compile(r"^<[^<>]+>$")
_FINISHED_TURN_STATES: frozenset[str] = frozenset({"completed", "failed", "recovered"})
_RUNNING_TURN_STATES: frozenset[str] = frozenset({"running"})
_NO_TRANSCRIPT_MARKERS: tuple[str, ...] = (
    "no durable transcript",
    "terminal ui",
)
# A session read that fails with these stops the tick even when it says "no transcript".
_STOP_FAULTS: frozenset[AoFault] = frozenset({AoFault.OFFLINE, AoFault.TRANSIENT})


@dataclass(frozen=True, slots=True)
class TranscriptRead:
    """What one `ao session get` tells us: turns plus the newest durable entry."""

    last_turn: TurnSnapshot | None
    open_turn: TurnSnapshot | None
    progress: ProgressSnapshot | None
    failed_turns: tuple[TurnSnapshot, ...] = ()
    progress_readable: bool = True
    progress_covers_turn: bool = True
    completed_turns: tuple[TurnSnapshot, ...] = ()
    last_turn_reply: TurnReply = "unknown"
    last_turn_asked_at: datetime | None = None
    closure: ClosureSignal | None = None


def _parse_progress(payload: Any) -> tuple[ProgressSnapshot | None, bool]:
    """Return the newest output the harness produced, and whether we could look.

    "No readable output" and "no output" lead to different notices: the first is
    silence of ours, the second the worker's. Only a readable window with either
    no entry or a dated one justifies a claim about the worker.
    """
    if not isinstance(payload, dict):
        return None, False
    transcript = payload.get("transcript")
    if not isinstance(transcript, dict):
        return None, False
    raw_entries = transcript.get("entries")
    if not isinstance(raw_entries, list):
        return None, False

    newest_at: datetime | None = None
    newest_entry: Mapping[str, Any] | None = None
    newest_sequence: int | None = None
    undated_sequences: list[int] = []
    undated_unordered = False
    for item in raw_entries:
        if not isinstance(item, Mapping):
            continue
        if _is_model_input(item):
            continue
        sequence = _entry_sequence(item)
        raw_at = item.get("createdAt")
        entry_at: datetime | None = None
        if isinstance(raw_at, str) and raw_at:
            try:
                entry_at = parse_utc_timestamp(raw_at)
            except ValueError:
                entry_at = None
        if entry_at is None:
            if sequence is None:
                undated_unordered = True
            else:
                undated_sequences.append(sequence)
            continue
        if newest_at is None or entry_at > newest_at:
            newest_at = entry_at
            newest_entry = item
            newest_sequence = sequence

    if newest_at is None or newest_entry is None:
        # Output exists but carries no usable date: we cannot claim the worker is
        # silent, only that we cannot tell.
        return None, not (undated_sequences or undated_unordered)

    # An entry we cannot date may still be the newest output. Its sequence settles
    # that: anything past the dated entry we found means we cannot time the window,
    # and without a sequence on the dated entry we cannot prove the order at all.
    if undated_unordered:
        return None, False
    if undated_sequences:
        if newest_sequence is None or max(undated_sequences) > newest_sequence:
            return None, False

    raw_turn_id = newest_entry.get("turnId")
    turn_id = raw_turn_id if isinstance(raw_turn_id, str) and raw_turn_id else None
    return (
        ProgressSnapshot(
            last_entry_at=newest_at,
            last_step=_describe_entry(newest_entry),
            turn_id=turn_id,
        ),
        True,
    )


def _entry_sequence(entry: Mapping[str, Any]) -> int | None:
    """Return the transcript sequence AO assigns to an entry, when it is readable."""
    raw = entry.get("sequence")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdecimal():
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _is_model_input(entry: Mapping[str, Any]) -> bool:
    """Return True for an entry that carries a prompt into the session."""
    if entry.get("role") == "user":
        return True
    return entry.get("origin") in ("human", "automation")


def _is_model_output(entry: Mapping[str, Any]) -> bool:
    """Return True for the model's own reply: the only answer a turn can leave."""
    return entry.get("role") == "assistant"


def _entry_at(entry: Mapping[str, Any]) -> datetime | None:
    """The instant of one transcript entry, or None when it cannot be read."""
    raw = entry.get("createdAt")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return parse_utc_timestamp(raw)
    except ValueError:
        return None


def _entry_id(entry: Mapping[str, Any]) -> str | None:
    """Stable episode id of one transcript entry: id, else turnId, else seqN."""
    for key in ("id", "turnId"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.strip():
            cleaned = raw.strip()
            return None if ":" in cleaned else cleaned
    seq = _entry_sequence(entry)
    return f"seq{seq}" if seq is not None else None


def _parse_declaration_lines(text: str) -> tuple[ClosureKind, str, bool] | None:
    """Return the last top-level closure/reopen line outside code fences, if any."""
    in_fence = False
    found: tuple[ClosureKind, str, bool] | None = None
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        marker: tuple[ClosureKind, str] | None = None
        if line.startswith(CLOSURE_MARKER):
            marker = ("closed", CLOSURE_MARKER)
        elif line.startswith(REOPEN_MARKER):
            marker = ("reopened", REOPEN_MARKER)
        if marker is None:
            continue
        kind, prefix = marker
        body = line[len(prefix) :].strip()
        truncated = bool(_OMISSION_RE.search(line))
        if not truncated and _PLACEHOLDER_SUMMARY_RE.fullmatch(body):
            continue
        found = (kind, body, truncated)
    return found


def _parse_closure(
    payload: Any, open_turn: TurnSnapshot | None
) -> tuple[ClosureSignal | None, bool]:
    """Newest explicit closure/reopen declaration from an orchestrator's transcript.

    Returns `(signal, needs_uncapped)`: `needs_uncapped` is True only when the newest
    visible declaration line was elided by `--cap 400`, so a caller may re-read once
    with `--cap 0` and still fail open (`None`) if that re-read fails.
    """
    transcript = payload.get("transcript") if isinstance(payload, Mapping) else None
    entries = transcript.get("entries") if isinstance(transcript, Mapping) else None
    if not isinstance(entries, list) or transcript.get("order", "oldest_first") != "oldest_first":
        return None, False
    latest: ClosureSignal | None = None
    latest_truncated = False
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        if item.get("role") != "assistant" or item.get("kind") != "message":
            continue
        if item.get("streaming") is True:
            continue
        if open_turn is not None and item.get("turnId") == open_turn.id:
            continue
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            continue
        parsed = _parse_declaration_lines(raw_text)
        if parsed is None:
            continue
        kind, summary, truncated = parsed
        declared_at = _entry_at(item)
        entry_id = _entry_id(item)
        if truncated:
            latest = None
            latest_truncated = True
            continue
        latest_truncated = False
        if declared_at is None or entry_id is None:
            latest = None
            continue
        latest = ClosureSignal(id=entry_id, kind=kind, declared_at=declared_at, summary=summary)
    return latest, latest_truncated


def _turn_reply(payload: Any, turn: TurnSnapshot | None) -> tuple[TurnReply, datetime | None]:
    """Return whether `turn` left its own reply, and when it was last asked.

    A turn was answered when an assistant message of that turn lands at or after its
    last prompt. Activities are not replies: the real 2026-12-05 turn reasoned once
    and then died. Anything we cannot place in order is `unknown`, and `unknown`
    never becomes an alert.
    """
    if turn is None:
        return "unknown", None
    transcript = payload.get("transcript") if isinstance(payload, Mapping) else None
    entries = transcript.get("entries") if isinstance(transcript, Mapping) else None
    if not isinstance(entries, list) or transcript.get("order", "oldest_first") != "oldest_first":
        return "unknown", None
    asked: tuple[datetime, int] | None = None
    replied: tuple[datetime, int] | None = None
    for position, item in enumerate(entries):
        if not isinstance(item, Mapping) or item.get("turnId") != turn.id:
            continue
        at = _entry_at(item)
        if at is None:
            return "unknown", None
        if _is_model_input(item):
            asked = (at, position)
        elif _is_model_output(item):
            replied = (at, position)
    if asked is None:
        return "unknown", None
    reply: TurnReply = "answered" if replied is not None and replied >= asked else "unanswered"
    return reply, asked[0]


def _describe_entry(entry: Mapping[str, Any]) -> str:
    """Name the last step in plain words for the coordinator's alert."""
    kind = entry.get("activityKind") or entry.get("kind")
    label = kind if isinstance(kind, str) and kind else "entrada"
    summary = entry.get("summary")
    if not isinstance(summary, str):
        summary = entry.get("text")
    detail = " ".join(summary.split()) if isinstance(summary, str) else ""
    if not detail:
        return label
    return f"{label}: {detail[:120]}"


@dataclass(frozen=True, slots=True)
class ParsedTurns:
    """Turns worth acting on, each with the order the coordinator reasons about."""

    last_finished: TurnSnapshot | None
    running: TurnSnapshot | None
    failed: tuple[TurnSnapshot, ...]
    completed: tuple[TurnSnapshot, ...] = ()


def _unknown_turn_position(item: Mapping[str, Any]) -> datetime | None:
    """The moment an unreadable-state turn claims, or None when it cannot be placed."""
    raw = item.get("requestedAt") or item.get("startedAt")
    if isinstance(raw, str) and raw:
        try:
            return parse_utc_timestamp(raw)
        except ValueError:
            return None
    return None


def _parse_turn(item: Mapping[str, Any], turn_id: str, state: str) -> TurnSnapshot | str | None:
    """One readable turn, or the reason a finished one cannot be read.

    An in-flight turn with no usable date cannot place itself on the timeline, so it
    is skipped instead of aborting the tick; a finished one is a contract error.
    """
    if state in _RUNNING_TURN_STATES:
        # A running turn is timed from when it started, not when it was asked for:
        # the real successor was requested at 00:49:25Z and started at 01:03:06Z,
        # and using the request time hides 14 minutes of silence.
        started_raw = item.get("startedAt") or item.get("requestedAt")
    else:
        started_raw = item.get("requestedAt") or item.get("startedAt")
    if not isinstance(started_raw, str) or not started_raw:
        return "finished turn missing 'requestedAt'" if state in _FINISHED_TURN_STATES else None
    try:
        started_at = parse_utc_timestamp(started_raw)
    except ValueError as exc:
        return f"turn invalid 'requestedAt': {exc}" if state in _FINISHED_TURN_STATES else None
    completed_at: datetime | None = None
    completed_raw = item.get("completedAt")
    if isinstance(completed_raw, str) and completed_raw:
        try:
            completed_at = parse_utc_timestamp(completed_raw)
        except ValueError as exc:
            if state in _FINISHED_TURN_STATES:
                return f"turn invalid 'completedAt': {exc}"
    raw_error = item.get("errorMessage")
    if raw_error is not None and not isinstance(raw_error, str):
        return "turn 'errorMessage' must be a string or null"
    return TurnSnapshot(
        id=turn_id,
        state=state,  # type: ignore[arg-type]
        started_at=started_at,
        completed_at=completed_at,
        error=raw_error or None,
    )


def _newest_orderable(
    turns: list[TurnSnapshot],
    unknown_positions: list[datetime],
    unorderable_unknown: bool,
) -> TurnSnapshot | None:
    """The newest turn, unless an unreadable-state turn could be newer still."""
    if not turns or unorderable_unknown:
        return None
    newest = max(turns, key=lambda turn: (turn.started_at, turn.id))
    if unknown_positions and max(unknown_positions) >= newest.started_at:
        return None
    return newest


def _parse_turns(payload: Any) -> ParsedTurns | str:
    """Pick the newest finished and running turns, and retain all failures and completions."""
    if not isinstance(payload, dict):
        return "session get payload is not a JSON object"
    transcript = payload.get("transcript")
    if not isinstance(transcript, dict):
        return "session get payload is missing the 'transcript' object"
    if "turns" not in transcript or transcript.get("turns") is None:
        return ParsedTurns(last_finished=None, running=None, failed=())
    raw_turns = transcript.get("turns")
    if not isinstance(raw_turns, list):
        return "field 'turns' must be a list"

    finished: list[TurnSnapshot] = []
    running: list[TurnSnapshot] = []
    unknown_positions: list[datetime] = []
    unorderable_unknown = False
    for item in raw_turns:
        if not isinstance(item, dict):
            return "turn item is not an object"
        turn_id = item.get("id")
        if not isinstance(turn_id, str) or not turn_id:
            return "turn item missing string 'id'"
        state = item.get("state")
        if not isinstance(state, str) or state not in VALID_TURN_STATES:
            position = _unknown_turn_position(item)
            if position is None:
                unorderable_unknown = True
            else:
                unknown_positions.append(position)
            continue
        snapshot = _parse_turn(item, turn_id, state)
        if isinstance(snapshot, str):
            return snapshot
        if snapshot is None:
            continue
        if state in _FINISHED_TURN_STATES:
            finished.append(snapshot)
        elif state in _RUNNING_TURN_STATES:
            running.append(snapshot)

    failed = tuple(
        sorted(
            (turn for turn in finished if turn.state == "failed"),
            key=lambda turn: (turn.started_at, turn.id),
            reverse=True,
        )
    )
    return ParsedTurns(
        last_finished=_newest_orderable(finished, unknown_positions, unorderable_unknown),
        running=_newest_orderable(running, unknown_positions, unorderable_unknown),
        failed=failed,
        completed=tuple(turn for turn in finished if turn.state == "completed"),
    )


def _window_covers_turn(payload: Mapping[str, Any], open_turn: TurnSnapshot | None) -> bool:
    """Return True when the window reaches back to the open turn's first instant.

    The notice may only claim "no output since the turn started" when this is True.
    The window counts messages, not entries, so it can start after the turn did.
    """
    if open_turn is None:
        return True
    transcript = payload.get("transcript")
    if not isinstance(transcript, Mapping):
        return False
    has_more = transcript.get("hasMoreBefore")
    if has_more is False:
        return True
    # A missing flag is drift, not proof that the window reached the beginning.
    raw_entries = transcript.get("entries")
    if not isinstance(raw_entries, list):
        return False
    earliest: datetime | None = None
    for item in raw_entries:
        if not isinstance(item, Mapping):
            continue
        raw_at = item.get("createdAt")
        if not isinstance(raw_at, str) or not raw_at:
            continue
        try:
            entry_at = parse_utc_timestamp(raw_at)
        except ValueError:
            continue
        if earliest is None or entry_at < earliest:
            earliest = entry_at
    if earliest is None:
        return False
    return earliest <= open_turn.started_at


def _quota_error_lost_its_middle(parsed: ParsedTurns) -> bool:
    """Return True when a failed turn's error came back elided by the CLI cap."""
    for turn in (*parsed.failed,):
        if isinstance(turn.error, str) and _TRUNCATED_FIELD_RE.search(turn.error):
            return True
    return False


def _read_transcript(
    client: AoClient,
    session: SessionSnapshot,
) -> TranscriptRead | None | AoError:
    """Read the newest transcript window: turns plus the newest entry that dates it.

    AO 0.15.3 omits `turns` when the requested entry window does not cross a turn
    boundary. That is not a contract error: retry once with a wider window, then
    keep the turns unknown while still using the entries of the widest window.
    """
    windows = (TURN_TRANSCRIPT_ENTRIES, TURN_TRANSCRIPT_RETRY_ENTRIES)
    progress: ProgressSnapshot | None = None
    progress_readable = True
    last_payload: dict[str, Any] | None = None
    last_window = TURN_TRANSCRIPT_ENTRIES

    for window in windows:
        template = (
            f"ao session get <session> --transcript {window} --cap {TURN_TRANSCRIPT_CAP} --json"
        )
        turn_payload = client.read(template, [session.id], item_scoped=True, want_object=True)
        if isinstance(turn_payload, AoError):
            if turn_payload.fault not in _STOP_FAULTS and turn_payload.mentions(
                _NO_TRANSCRIPT_MARKERS
            ):
                return None
            return turn_payload
        transcript = turn_payload.get("transcript")
        if not isinstance(transcript, dict):
            return client.shape_error(
                template, [session.id], "session get payload is missing the 'transcript' object"
            )
        last_payload = turn_payload
        last_window = window
        parsed_progress, entries_readable = _parse_progress(turn_payload)
        if not entries_readable:
            progress_readable = False
        elif parsed_progress is not None:
            progress = parsed_progress
        if "turns" not in transcript or transcript.get("turns") is None:
            continue
        parsed_turns = _parse_turns(turn_payload)
        if isinstance(parsed_turns, str):
            return client.shape_error(template, [session.id], parsed_turns)
        closure: ClosureSignal | None = None
        closure_truncated = False
        if session.role == "orchestrator":
            closure, closure_truncated = _parse_closure(turn_payload, parsed_turns.running)
        if _quota_error_lost_its_middle(parsed_turns) or closure_truncated:
            # The cap elided a quota error or the newest closure line. Re-read the
            # same window with no cap: only the number changes, the read stays the same.
            full_payload = client.read(
                f"ao session get <session> --transcript {window} "
                f"--cap {TURN_TRANSCRIPT_FULL_CAP} --json",
                [session.id],
                item_scoped=True,
                want_object=True,
                counted=False,
            )
            if not isinstance(full_payload, AoError):
                full_turns = _parse_turns(full_payload)
                if not isinstance(full_turns, str):
                    full_progress, full_readable = _parse_progress(full_payload)
                    parsed_turns = full_turns
                    turn_payload = full_payload
                    if full_readable and full_progress is not None:
                        progress = full_progress
                        progress_readable = True
                    if session.role == "orchestrator":
                        closure, _ = _parse_closure(full_payload, parsed_turns.running)
        reply, asked_at = _turn_reply(turn_payload, parsed_turns.last_finished)
        return TranscriptRead(
            last_turn=parsed_turns.last_finished,
            open_turn=parsed_turns.running,
            progress=progress,
            failed_turns=parsed_turns.failed,
            completed_turns=parsed_turns.completed,
            progress_readable=progress_readable,
            progress_covers_turn=_window_covers_turn(turn_payload, parsed_turns.running),
            last_turn_reply=reply,
            last_turn_asked_at=asked_at,
            closure=closure,
        )
    fallback_closure: ClosureSignal | None = None
    if session.role == "orchestrator" and last_payload is not None:
        fallback_closure, fallback_truncated = _parse_closure(last_payload, None)
        if fallback_truncated:
            full_payload = client.read(
                f"ao session get <session> --transcript {last_window} "
                f"--cap {TURN_TRANSCRIPT_FULL_CAP} --json",
                [session.id],
                item_scoped=True,
                want_object=True,
                counted=False,
            )
            if not isinstance(full_payload, AoError):
                fallback_closure, _ = _parse_closure(full_payload, None)
                full_progress, full_readable = _parse_progress(full_payload)
                if full_readable and full_progress is not None:
                    progress = full_progress
                    progress_readable = True
    return TranscriptRead(
        last_turn=None,
        open_turn=None,
        progress=progress,
        progress_readable=progress_readable,
        closure=fallback_closure,
    )
