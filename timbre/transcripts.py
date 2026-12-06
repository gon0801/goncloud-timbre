"""Turn and progress reading of one `ao session get` window.

AO 0.15.3 omits `turns` when the window does not cross a turn boundary; a wider
window retries once. The entries still date the worker's newest output, and an entry
we cannot date must never be read as silence (plan §6.2). `_read_transcript` is the
single entry point `read_foto` calls.

`_parse_window` is the one AO -> Timbre frontier: it walks `transcript.entries` once
into typed `TranscriptEntry` values, and every consumer below reads that window
instead of the raw payload.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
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
class TranscriptEntry:
    """One transcript entry, already reduced to the fields Timbre reads."""

    id: str | None
    created_at: datetime | None
    sequence: int | None
    turn_id: str | None
    role: str | None
    kind: str | None
    origin: str | None
    activity_kind: str | None
    streaming: bool
    text: str | None
    summary: str | None

    @property
    def is_model_input(self) -> bool:
        return self.role == "user" or self.origin in ("human", "automation")

    @property
    def is_model_output(self) -> bool:
        return self.role == "assistant"

    @property
    def stable_id(self) -> str | None:
        """Stable episode id of one entry: id, else turnId, else seqN."""
        for raw in (self.id, self.turn_id):
            if raw is not None and raw.strip():
                cleaned = raw.strip()
                return None if ":" in cleaned else cleaned
        return f"seq{self.sequence}" if self.sequence is not None else None


@dataclass(frozen=True, slots=True)
class TranscriptWindow:
    """One `ao session get` payload, parsed once at the AO frontier."""

    entries: tuple[TranscriptEntry, ...]
    entries_readable: bool
    oldest_first: bool
    has_more_before: bool | None
    has_turns: bool
    turns: tuple[Any, ...] = ()
    turns_shape_error: str | None = None
    payload_error: str | None = None


def _text_field(item: Mapping[str, Any], key: str) -> str | None:
    """A string field of one raw entry, or None when the value is anything else."""
    raw = item.get(key)
    return raw if isinstance(raw, str) else None


def _transcript_entry(item: Mapping[str, Any]) -> TranscriptEntry:
    """Reduce one raw entry to the fields Timbre reads; never raises on a bad value."""
    raw_turn = item.get("turnId")
    return TranscriptEntry(
        id=_text_field(item, "id"),
        created_at=_entry_at(item),
        sequence=_entry_sequence(item),
        turn_id=raw_turn if isinstance(raw_turn, str) and raw_turn else None,
        role=_text_field(item, "role"),
        kind=_text_field(item, "kind"),
        origin=_text_field(item, "origin"),
        activity_kind=_text_field(item, "activityKind"),
        streaming=item.get("streaming") is True,
        text=_text_field(item, "text"),
        summary=_text_field(item, "summary"),
    )


def _parse_window(payload: Any) -> TranscriptWindow:
    """Parse one `ao session get` payload into the typed window every reader uses.

    A missing payload or transcript is a `payload_error` that `_read_transcript`
    turns into a shape error; an unreadable `entries` degrades to
    `entries_readable=False` instead of raising.
    """
    if not isinstance(payload, Mapping):
        return TranscriptWindow(
            entries=(),
            entries_readable=False,
            oldest_first=False,
            has_more_before=None,
            has_turns=False,
            payload_error="session get payload is not a JSON object",
        )
    transcript = payload.get("transcript")
    if not isinstance(transcript, Mapping):
        return TranscriptWindow(
            entries=(),
            entries_readable=False,
            oldest_first=False,
            has_more_before=None,
            has_turns=False,
            payload_error="session get payload is missing the 'transcript' object",
        )
    raw_more = transcript.get("hasMoreBefore")
    has_more_before = raw_more if isinstance(raw_more, bool) else None
    has_turns = "turns" in transcript and transcript.get("turns") is not None
    turns: tuple[Any, ...] = ()
    turns_shape_error: str | None = None
    if has_turns:
        raw_turns = transcript.get("turns")
        if not isinstance(raw_turns, list):
            turns_shape_error = "field 'turns' must be a list"
        else:
            turns = tuple(raw_turns)
    raw_entries = transcript.get("entries")
    if not isinstance(raw_entries, list):
        return TranscriptWindow(
            entries=(),
            entries_readable=False,
            oldest_first=False,
            has_more_before=has_more_before,
            has_turns=has_turns,
            turns=turns,
            turns_shape_error=turns_shape_error,
        )
    entries = tuple(
        _transcript_entry(item) for item in raw_entries if isinstance(item, Mapping)
    )
    return TranscriptWindow(
        entries=entries,
        entries_readable=True,
        oldest_first=transcript.get("order", "oldest_first") == "oldest_first",
        has_more_before=has_more_before,
        has_turns=has_turns,
        turns=turns,
        turns_shape_error=turns_shape_error,
    )


def _parse_progress(window: TranscriptWindow) -> tuple[ProgressSnapshot | None, bool]:
    """Return the newest output the harness produced, and whether we could look.

    "No readable output" and "no output" lead to different notices: the first is
    silence of ours, the second the worker's. Only a readable window with either
    no entry or a dated one justifies a claim about the worker.
    """
    if not window.entries_readable:
        return None, False

    newest_at: datetime | None = None
    newest_entry: TranscriptEntry | None = None
    newest_sequence: int | None = None
    undated_sequences: list[int] = []
    undated_unordered = False
    for entry in window.entries:
        if entry.is_model_input:
            continue
        sequence = entry.sequence
        entry_at = entry.created_at
        if entry_at is None:
            if sequence is None:
                undated_unordered = True
            else:
                undated_sequences.append(sequence)
            continue
        if newest_at is None or entry_at > newest_at:
            newest_at = entry_at
            newest_entry = entry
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

    return (
        ProgressSnapshot(
            last_entry_at=newest_at,
            last_step=_describe_entry(newest_entry),
            turn_id=newest_entry.turn_id,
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


def _entry_at(entry: Mapping[str, Any]) -> datetime | None:
    """The instant of one transcript entry, or None when it cannot be read.

    The single place where an entry's `createdAt` becomes a `datetime`.
    """
    raw = entry.get("createdAt")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return parse_utc_timestamp(raw)
    except ValueError:
        return None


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
    window: TranscriptWindow, open_turn: TurnSnapshot | None
) -> tuple[ClosureSignal | None, bool]:
    """Newest explicit closure/reopen declaration from an orchestrator's transcript.

    Returns `(signal, needs_uncapped)`: `needs_uncapped` is True only when the newest
    visible declaration line was elided by `--cap 400`, so a caller may re-read once
    with `--cap 0` and still fail open (`None`) if that re-read fails.
    """
    if not window.entries_readable or not window.oldest_first:
        return None, False
    latest: ClosureSignal | None = None
    latest_truncated = False
    for entry in window.entries:
        if entry.role != "assistant" or entry.kind != "message":
            continue
        if entry.streaming:
            continue
        if open_turn is not None and entry.turn_id == open_turn.id:
            continue
        if entry.text is None:
            continue
        parsed = _parse_declaration_lines(entry.text)
        if parsed is None:
            continue
        kind, summary, truncated = parsed
        if truncated:
            latest = None
            latest_truncated = True
            continue
        latest_truncated = False
        if entry.created_at is None or entry.stable_id is None:
            latest = None
            continue
        latest = ClosureSignal(
            id=entry.stable_id,
            kind=kind,
            declared_at=entry.created_at,
            summary=summary,
        )
    return latest, latest_truncated


def _turn_reply(
    window: TranscriptWindow, turn: TurnSnapshot | None
) -> tuple[TurnReply, datetime | None]:
    """Return whether `turn` left its own reply, and when it was last asked.

    A turn was answered when an assistant message of that turn lands at or after its
    last prompt. Activities are not replies: the real 2026-12-05 turn reasoned once
    and then died. Anything we cannot place in order is `unknown`, and `unknown`
    never becomes an alert.
    """
    if turn is None:
        return "unknown", None
    if not window.entries_readable or not window.oldest_first:
        return "unknown", None
    asked: tuple[datetime, int] | None = None
    replied: tuple[datetime, int] | None = None
    for position, entry in enumerate(window.entries):
        if entry.turn_id != turn.id:
            continue
        at = entry.created_at
        if at is None:
            return "unknown", None
        if entry.is_model_input:
            asked = (at, position)
        elif entry.is_model_output:
            replied = (at, position)
    if asked is None:
        return "unknown", None
    reply: TurnReply = "answered" if replied is not None and replied >= asked else "unanswered"
    return reply, asked[0]


def _describe_entry(entry: TranscriptEntry) -> str:
    """Name the last step in plain words for the coordinator's alert."""
    kind = entry.activity_kind or entry.kind
    label = kind if kind else "entrada"
    detail_source = entry.summary if entry.summary is not None else entry.text
    detail = " ".join(detail_source.split()) if detail_source is not None else ""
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


def _parse_turns(window: TranscriptWindow) -> ParsedTurns | str:
    """Pick the newest finished and running turns, and retain all failures and completions."""
    if window.payload_error is not None:
        return window.payload_error
    if not window.has_turns:
        return ParsedTurns(last_finished=None, running=None, failed=())
    if window.turns_shape_error is not None:
        return window.turns_shape_error

    finished: list[TurnSnapshot] = []
    running: list[TurnSnapshot] = []
    unknown_positions: list[datetime] = []
    unorderable_unknown = False
    for item in window.turns:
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


def _window_covers_turn(window: TranscriptWindow, open_turn: TurnSnapshot | None) -> bool:
    """Return True when the window reaches back to the open turn's first instant.

    The notice may only claim "no output since the turn started" when this is True.
    The window counts messages, not entries, so it can start after the turn did.
    """
    if open_turn is None:
        return True
    if window.has_more_before is False:
        return True
    # A missing flag is drift, not proof that the window reached the beginning.
    if not window.entries_readable:
        return False
    earliest: datetime | None = None
    for entry in window.entries:
        entry_at = entry.created_at
        if entry_at is None:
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


def _reread_uncapped(
    client: AoClient,
    session: SessionSnapshot,
    window_size: int,
    *,
    expect_turns: bool,
) -> tuple[TranscriptWindow, ParsedTurns | None] | None:
    """Re-read the same window with no cap, when the cap hid a quota hour or closure line.

    Returns `None` when the re-read fails or, for a turn read, when its turns cannot
    be parsed: the caller then keeps the capped reading (or fails open for closure).
    """
    template = (
        f"ao session get <session> --transcript {window_size} "
        f"--cap {TURN_TRANSCRIPT_FULL_CAP} --json"
    )
    payload = client.read(
        template,
        [session.id],
        item_scoped=True,
        want_object=True,
        counted=False,
    )
    if isinstance(payload, AoError):
        return None
    window = _parse_window(payload)
    if not expect_turns:
        return window, None
    parsed = _parse_turns(window)
    if isinstance(parsed, str):
        return None
    return window, parsed


def _read_transcript(
    client: AoClient,
    session: SessionSnapshot,
) -> SessionSnapshot | AoError:
    """Read the newest transcript window and return the enriched session.

    AO 0.15.3 omits `turns` when the requested entry window does not cross a turn
    boundary. That is not a contract error: retry once with a wider window, then
    keep the turns unknown while still using the entries of the widest window.
    """
    windows = (TURN_TRANSCRIPT_ENTRIES, TURN_TRANSCRIPT_RETRY_ENTRIES)
    progress: ProgressSnapshot | None = None
    progress_readable = True
    last_window: TranscriptWindow | None = None
    last_size = TURN_TRANSCRIPT_ENTRIES

    for window_size in windows:
        template = (
            f"ao session get <session> --transcript {window_size} "
            f"--cap {TURN_TRANSCRIPT_CAP} --json"
        )
        turn_payload = client.read(template, [session.id], item_scoped=True, want_object=True)
        if isinstance(turn_payload, AoError):
            if turn_payload.fault not in _STOP_FAULTS and turn_payload.mentions(
                _NO_TRANSCRIPT_MARKERS
            ):
                return session
            return turn_payload
        window = _parse_window(turn_payload)
        if window.payload_error is not None:
            return client.shape_error(template, [session.id], window.payload_error)
        last_window = window
        last_size = window_size
        parsed_progress, entries_readable = _parse_progress(window)
        if not entries_readable:
            progress_readable = False
        elif parsed_progress is not None:
            progress = parsed_progress
        if not window.has_turns:
            continue
        parsed_turns = _parse_turns(window)
        if isinstance(parsed_turns, str):
            return client.shape_error(template, [session.id], parsed_turns)
        closure: ClosureSignal | None = None
        closure_truncated = False
        if session.role == "orchestrator":
            closure, closure_truncated = _parse_closure(window, parsed_turns.running)
        if _quota_error_lost_its_middle(parsed_turns) or closure_truncated:
            # The cap elided a quota error or the newest closure line. Re-read the
            # same window with no cap: only the number changes, the read stays the same.
            reread = _reread_uncapped(
                client, session, window_size, expect_turns=True
            )
            if reread is not None:
                full_window, full_turns = reread
                if full_turns is not None:
                    parsed_turns = full_turns
                    window = full_window
                    full_progress, full_readable = _parse_progress(full_window)
                    if full_readable and full_progress is not None:
                        progress = full_progress
                        progress_readable = True
                    if session.role == "orchestrator":
                        closure, _ = _parse_closure(full_window, parsed_turns.running)
        reply, asked_at = _turn_reply(window, parsed_turns.last_finished)
        return replace(
            session,
            last_turn=parsed_turns.last_finished,
            open_turn=parsed_turns.running,
            progress=progress,
            failed_turns=parsed_turns.failed,
            completed_turns=parsed_turns.completed,
            progress_readable=progress_readable,
            progress_covers_turn=_window_covers_turn(window, parsed_turns.running),
            last_turn_reply=reply,
            last_turn_asked_at=asked_at,
            closure=closure,
        )

    fallback_closure: ClosureSignal | None = None
    if session.role == "orchestrator" and last_window is not None:
        fallback_closure, fallback_truncated = _parse_closure(last_window, None)
        if fallback_truncated:
            reread = _reread_uncapped(
                client, session, last_size, expect_turns=False
            )
            if reread is not None:
                full_window, _ = reread
                fallback_closure, _ = _parse_closure(full_window, None)
                full_progress, full_readable = _parse_progress(full_window)
                if full_readable and full_progress is not None:
                    progress = full_progress
                    progress_readable = True
    return replace(
        session,
        last_turn=None,
        open_turn=None,
        progress=progress,
        failed_turns=(),
        completed_turns=(),
        progress_readable=progress_readable,
        progress_covers_turn=True,
        last_turn_reply="unknown",
        last_turn_asked_at=None,
        closure=fallback_closure,
    )
