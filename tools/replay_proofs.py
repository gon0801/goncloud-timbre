"""The proofs that explain a difference between two replay traces.

`tools/replay_diff.py` compares the ticks and owns the CLI; this module owns the
proofs themselves — B4, B4-dry, cuota-dry, textos, dry_run_after_wake, saldo-gana,
F2b-silencio and sticky — so the CLI and its `state.json` comparison stay together.
Nothing here starts a checkout or runs a scenario: every function reads two traces
and, when the proof needs one, the evidence that travels beside them.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import hashlib
import json
import re
from typing import Any


ESCALATION_MARK = "El coordinador no respondió"


def first_difference(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> int | None:
    for index in range(max(len(left), len(right))):
        a = left[index] if index < len(left) else None
        b = right[index] if index < len(right) else None
        if a != b:
            return index
    return None


def _mentions(text: str, project: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(project)}(?![\w-])", text) is not None


def _escalations(tick: dict[str, Any]) -> Counter[str]:
    found: Counter[str] = Counter()
    for text in tick.get("telegrams", []):
        if ESCALATION_MARK in text and "proyecto " in text:
            found[text.split("proyecto ", 1)[1].split(".", 1)[0]] += 1
    return found


def _key_project(key: str) -> str | None:
    parts = key.split(":")
    return parts[1] if len(parts) > 1 else None


def _removed(old: Any, new: Any) -> list[Any] | None:
    """The entries the head dropped, keeping the base's order; None when one was added."""
    old_items = old if isinstance(old, list) else []
    new_items = new if isinstance(new, list) else []
    dropped: list[Any] = []
    index = 0
    for item in old_items:
        if index < len(new_items) and item == new_items[index]:
            index += 1
        else:
            dropped.append(item)
    if index != len(new_items):
        return None
    return dropped


def _dry_only(b: dict[str, Any], h: dict[str, Any], field: str) -> tuple[dict, dict] | None:
    """Both ticks rehearse and only `dry.<field>` differs: their two dry maps, or None."""
    if not b.get("dry_run") or not h.get("dry_run"):
        return None
    if any(b.get(name) != h.get(name) for name in (set(b) | set(h)) - {"dry"}):
        return None
    b_dry, h_dry = b.get("dry") or {}, h.get("dry") or {}
    if any(b_dry.get(name) != h_dry.get(name) for name in (set(b_dry) | set(h_dry))
           if name != field):
        return None
    return b_dry, h_dry


def b4_dry(base: list[dict[str, Any]], head: list[dict[str, Any]]) -> bool:
    """True only when B4 explains every rehearsal that escalated a project twice.

    The base decided B4 inside the outlet, with the silence the real one writes, so a
    rehearsal (`_Channel.silence` writes nothing) escalated every notice of a project
    it had already escalated, tick after tick. The head remembers the escalation for
    the tick, so both modes escalate once. Every differing tick is a rehearsal in both
    traces, and only its `dry.escalations` changes: the base names some projects twice
    or more and the head names each of them exactly once, dropping nothing but the
    repeats. Every other field of those ticks and every other tick is identical.
    """
    if base == head or len(base) != len(head):
        return False
    explained = False
    for b, h in zip(base, head):
        if b == h:
            continue
        dry = _dry_only(b, h, "escalations")
        if dry is None:
            return False
        b_dry, h_dry = dry
        old = b_dry.get("escalations") or []
        new = h_dry.get("escalations") or []
        if not isinstance(old, list) or not isinstance(new, list):
            return False
        doubled = {project for project, count in Counter(old).items() if count >= 2}
        if not doubled or any(Counter(new)[project] != 1 for project in doubled):
            return False
        dropped = _removed(old, new)
        if dropped is None or not dropped:
            return False
        if not all(project in doubled for project in dropped):
            return False
        explained = True
    return explained


# The three entry notices a provider wait sends (`texts.entry_text`), by first line.
PROVIDER_NOTICE_MARKS = (
    "Se acabó la cuota en ",
    "Se acabó el saldo en ",
    "Se paró el proveedor en ",
)


def quota_silenced_dry(base: list[dict[str, Any]], head: list[dict[str, Any]]) -> bool:
    """True only when every rehearsal difference is the provider notice of a silenced project.

    The base decided the silence inside `RealOutlet.notify_quota`, so a rehearsal
    announced the entry notice of a silenced project that the real tick dropped, once
    per dry tick until the wait ended. The head decides it in `decide`, so neither mode
    says it. Every differing tick is a rehearsal in both traces, and only its
    `dry.telegrams` changes: the head drops one or more provider entry notices, adds
    none and keeps the rest in order, and each one it drops names a project the tick
    opened silenced. Every other field of those ticks and every other tick is identical.
    """
    if base == head or len(base) != len(head):
        return False
    explained = False
    for b, h in zip(base, head):
        if b == h:
            continue
        dry = _dry_only(b, h, "telegrams")
        if dry is None:
            return False
        b_dry, h_dry = dry
        old = b_dry.get("telegrams") or []
        new = h_dry.get("telegrams") or []
        if not isinstance(old, list) or not isinstance(new, list):
            return False
        silenced = set((b.get("state") or {}).get("silence") or {})
        dropped = _removed(old, new)
        if dropped is None or not dropped or not silenced:
            return False
        if not all(
            isinstance(text, str)
            and text.startswith(PROVIDER_NOTICE_MARKS)
            and any(_mentions(text, project) for project in silenced)
            for text in dropped
        ):
            return False
        explained = True
    return explained


def b4_difference(base: list[dict[str, Any]], head: list[dict[str, Any]]) -> bool:
    """True only when B4 (one escalation per project and tick) explains every difference.

    Exactly one tick differs. In it the base escalates some projects twice or more and
    the head escalates each of them exactly once. The head's Telegrams are the base's
    minus, for each of those projects, everything after its first escalation (the
    extra escalations and the notices B4 leaves waiting as silenced). The head's state
    is the base's minus marks and queued alerts of those projects. Nothing else moves:
    sends, recovers, silences, status, fact count and every other tick are identical.
    """
    at = first_difference(base, head)
    if at is None or len(base) != len(head):
        return False
    if any(base[i] != head[i] for i in range(len(base)) if i != at):
        return False
    b, h = base[at], head[at]
    doubled = {project for project, count in _escalations(b).items() if count >= 2}
    if not doubled or any(_escalations(h)[project] != 1 for project in doubled):
        return False
    if any(b.get(field) != h.get(field) for field in (set(b) | set(h)) - {"telegrams", "state"}):
        return False
    expected: list[str] = []
    escalated: set[str] = set()
    for text in b.get("telegrams", []):
        owner = next((project for project in sorted(doubled) if _mentions(text, project)), None)
        if owner is None:
            expected.append(text)
        elif owner not in escalated:
            expected.append(text)
            if ESCALATION_MARK in text:
                escalated.add(owner)
    if h.get("telegrams", []) != expected:
        return False
    bs, hs = b.get("state", {}), h.get("state", {})
    if any(bs.get(field) != hs.get(field) for field in (set(bs) | set(hs)) - {"sent+", "queue"}):
        return False
    base_marks, head_marks = bs.get("sent+", {}), hs.get("sent+", {})
    if any(base_marks.get(key) != value for key, value in head_marks.items()):
        return False
    if any(_key_project(key) not in doubled for key in set(base_marks) - set(head_marks)):
        return False
    base_queue, head_queue = bs.get("queue", []), hs.get("queue", [])
    dropped = [key for key in base_queue if key not in head_queue]
    if head_queue != [key for key in base_queue if key not in dropped]:
        return False
    return all(_key_project(key) in doubled for key in dropped)


# PR-ES: the four summaries as the base wrote them, and the one Spanish wording the
# head may use for each state. A head summary must match its pattern whole, and every
# group must give back the base's data: the same PR (in the sentence and in the merge
# command), the same short sha (and a merge head that starts with it), the same run
# and seconds. The base never named the reviewed worker, so `worker` only has to be
# someone other than the coordinator the notice goes to.
_ENGLISH_SUMMARIES: dict[str, re.Pattern[str]] = {
    "F2_pr_approved": re.compile(r"PR #(?P<pr>\d+) approved on (?P<sha>\S{1,8}) with CI (?P<state>passing|none)"),
    "F2_ci_done": re.compile(r"PR #(?P<pr>\d+) CI pending -> (?P<state>passing|failing) on (?P<sha>\S{1,8})"),
    "F3_review_cancelled": re.compile(r"PR #(?P<pr>\d+) review (?P<run>\S+) (?P<state>cancelled|failed)"),
    "F3_review_stalled": re.compile(
        r"PR #(?P<pr>\d+) review (?P<run>\S+) (?P<state>running|pending) for (?P<secs>\d+)s"),
}
_RERUN = r"Lanza otra con ao review trigger (?P<worker>\S+) --rerun o con otro revisor\."
_SPANISH_SUMMARIES: dict[str, dict[str, re.Pattern[str]]] = {
    "F2_pr_approved": {
        "passing": re.compile(r"PR #(?P<pr>\d+) aprobado sobre (?P<sha>\S+) con CI en verde\. Intégralo con "
                              r"gh pr merge (?P<merge_pr>\d+) --merge --match-head-commit (?P<head>\S+)\."),
        "none": re.compile(r"PR #(?P<pr>\d+) aprobado sobre (?P<sha>\S+) y no tiene CI\. Pega en el PR "
                           r"la salida real de las pruebas e intégralo con gh pr merge (?P<merge_pr>\d+) "
                           r"--merge --match-head-commit (?P<head>\S+)\."),
    },
    "F2_ci_done": {
        "passing": re.compile(r"PR #(?P<pr>\d+) en (?P<sha>\S+): CI terminó con éxito"),
        "failing": re.compile(r"PR #(?P<pr>\d+) en (?P<sha>\S+): CI terminó con fallo"),
    },
    "F3_review_cancelled": {
        "cancelled": re.compile(r"La revisión (?P<run>\S+) del PR #(?P<pr>\d+) se canceló\. " + _RERUN),
        "failed": re.compile(r"La revisión (?P<run>\S+) del PR #(?P<pr>\d+) falló\. " + _RERUN),
    },
    "F3_review_stalled": {
        "running": re.compile(r"La revisión (?P<run>\S+) del PR #(?P<pr>\d+) lleva (?P<secs>\d+)s "
                              r"en curso sin veredicto\. " + _RERUN),
        "pending": re.compile(r"La revisión (?P<run>\S+) del PR #(?P<pr>\d+) lleva (?P<secs>\d+)s "
                              r"pendiente sin veredicto\. " + _RERUN),
    },
}
_NOTICE = re.compile(r"\[TIMBRE\] (?P<label>[A-Za-z0-9_+]+) \((?P<pid>[^()]*)\): (?P<body>.*)", re.DOTALL)


def _segments(label: str, body: str) -> list[tuple[str, str]] | None:
    """A notice's facts as (kind, summary), the way `_notice_text` joined them."""
    kinds = label.split("+")
    if len(kinds) == 1:
        return [(label, body)]
    starts = list(re.finditer(rf"(?:^|; )({'|'.join(map(re.escape, kinds))}): ", body))
    if not starts or starts[0].start() != 0:
        return None
    return [(m.group(1), body[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(body)])
            for i, m in enumerate(starts)]


def _same_facts_in_spanish(kind: str, base: str, head: str, destination: str) -> bool:
    """The head's summary is the one Spanish wording of the base's English one, with its data."""
    english = _ENGLISH_SUMMARIES.get(kind)
    found = english.fullmatch(base) if english is not None else None
    if found is None:
        return False
    data = found.groupdict()
    state = data.pop("state")
    spanish = _SPANISH_SUMMARIES[kind][state].fullmatch(head)
    if spanish is None:
        return False
    said = spanish.groupdict()
    if any(said.get(name) != value for name, value in data.items()):
        return False
    if "merge_pr" in said and said["merge_pr"] != data["pr"]:
        return False
    if "head" in said and said["head"][:8] != data["sha"]:
        return False
    return "worker" not in said or said["worker"] != destination


def text_only_change(base: str, head: str, destination: str) -> bool:
    """True only when a notice changed nothing but the text of its F2a, F2b, F3a and F3b facts.

    Same kinds and project in the prefix, same facts in the same order; every other
    fact's summary byte for byte; each changed summary was the base's English one and
    the head's is the Spanish wording of the same state with the same data
    (`_SPANISH_SUMMARIES`). `destination` is the session the notice goes to.
    """
    b, h = _NOTICE.fullmatch(base), _NOTICE.fullmatch(head)
    if b is None or h is None or (b["label"], b["pid"]) != (h["label"], h["pid"]) or base == head:
        return False
    left, right = _segments(b["label"], b["body"]), _segments(h["label"], h["body"])
    if left is None or right is None or [k for k, _ in left] != [k for k, _ in right]:
        return False
    for (kind, old), (_, new) in zip(left, right):
        if old != new and not _same_facts_in_spanish(kind, old, new, destination):
            return False
    return True


def restore_texts(base: list[dict[str, Any]], head: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The head with each send that changed only by PR-ES text given back the base's text.

    A send is touched only when it is the same send of the same tick: same position,
    session and client_message_id. Everything else is left as the head had it, so
    whatever else differs still shows.
    """
    restored = json.loads(json.dumps(head))
    for b, h in zip(base, restored):
        for where in (lambda tick: tick, lambda tick: tick.get("dry", {})):
            old, new = where(b).get("sends"), where(h).get("sends")
            if not isinstance(old, list) or not isinstance(new, list) or len(old) != len(new):
                continue
            for i, (was, now) in enumerate(zip(old, new)):
                if (len(was) == len(now) == 3 and was[:2] == now[:2]
                        and isinstance(was[2], str) and isinstance(now[2], str)
                        and text_only_change(was[2], now[2], now[0])):
                    new[i] = [*now[:2], was[2]]
    return restored


REHEARSAL_NOTICE = re.compile(r"^\[TIMBRE\] [^()\s]+ \(([^()]*)\): ", re.DOTALL)


def _escalated_projects(tick: dict[str, Any]) -> list[str]:
    dry = tick.get("dry") or {}
    escalations = dry.get("escalations") or []
    return [project for project in escalations if isinstance(project, str)]


def _projects_of_sends(sends: Any) -> list[str] | None:
    """The project each dry send names in its notice head, or None if one is unreadable."""
    if not isinstance(sends, list):
        return None
    found: list[str] = []
    for send in sends:
        if not isinstance(send, list) or len(send) != 3 or not isinstance(send[2], str):
            return None
        match = REHEARSAL_NOTICE.match(send[2])
        if match is None:
            return None
        found.append(match.group(1))
    return found


def dry_run_after_wake(
    base: list[dict[str, Any]],
    head: list[dict[str, Any]],
    wake_evidence: tuple[list[Any], list[Any]] | None = None,
) -> bool:
    """True only when the one difference is a rehearsal showing the send the tick makes.

    Against a base without the PR8 delivery, a dry-run tick that confirms a wake in the
    same tick escalates a project whose streak the rehearsal had not reset; the head
    applies the confirmation, so it announces the ordinary send instead. What is proven
    here is exactly that: one tick differs, it is a `dry-run` tick in both traces, every
    other field of it — its real sends, recovers, Telegrams, silences, status, facts,
    violations and state — is identical, the base escalated one or more projects and the
    head escalates none, the base's own announcements are kept in order, and the head's
    extra announcements are distinct and counted one per escalation, each naming the
    project it replaces and going to the coordinator that tick woke.

    `wake_evidence` is `(base_wakes, head_wakes)`, one list per tick (see
    `tests/replay/harness.py`): without it nothing is declared, so a claim that cannot
    show the confirmed wake is never made. The trace itself keeps no wake confirmation,
    which is why the evidence travels beside it.
    """
    at = first_difference(base, head)
    if at is None or len(base) != len(head):
        return False
    if any(base[i] != head[i] for i in range(len(base)) if i != at):
        return False
    b, h = base[at], head[at]
    if not b.get("dry_run") or not h.get("dry_run"):
        return False
    if any(b.get(field) != h.get(field) for field in (set(b) | set(h)) - {"dry"}):
        return False
    b_dry, h_dry = b.get("dry") or {}, h.get("dry") or {}
    if any(b_dry.get(field) != h_dry.get(field) for field in (set(b_dry) | set(h_dry))
           if field not in ("sends", "escalations")):
        return False
    escalated = _escalated_projects(b)
    if not escalated or _escalated_projects(h):
        return False
    old = b_dry.get("sends") or []
    new = h_dry.get("sends") or []
    if not isinstance(old, list) or not isinstance(new, list) or new[: len(old)] != old:
        return False
    extras = new[len(old):]
    projects = _projects_of_sends(extras)
    if projects is None or not projects:
        return False
    if len({tuple(send) for send in extras}) != len(extras):
        return False  # a duplicated announcement is not a replacement
    if Counter(projects) != Counter(escalated):
        return False
    if wake_evidence is None:
        return False
    base_wakes, head_wakes = wake_evidence
    if not isinstance(base_wakes, list) or not isinstance(head_wakes, list):
        return False
    if len(base_wakes) != len(base) or len(head_wakes) != len(head):
        return False
    if base_wakes[at] != head_wakes[at]:
        return False
    woken = {
        wake.get("project_id"): wake.get("orch_id")
        for wake in head_wakes[at]
        if isinstance(wake, dict)
    }
    for send, project in zip(extras, projects):
        if not isinstance(send[0], str) or woken.get(project) != send[0]:
            return False  # the replacement must go to the coordinator that was woken
    return all(project in woken for project in escalated)


_F2B_KEY = re.compile(r"^f2b:(?P<pid>[^:]+):pr(?P<pr>\d+):(?P<head>[^:]+):(?P<state>passing|failing)$")


def _notice_cid(key: str) -> str:
    """`keys.client_message_id`: the id `ao send` receives for a notice key."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _solo_f2b_notice(message: Any) -> tuple[str, int, str, str] | None:
    """(project, PR, head as printed, CI state) when the notice is one F2_ci_done fact."""
    if not isinstance(message, str):
        return None
    notice = _NOTICE.fullmatch(message)
    if notice is None or notice["label"] != "F2_ci_done":
        return None
    for state, pattern in _SPANISH_SUMMARIES["F2_ci_done"].items():
        found = pattern.fullmatch(notice["body"])
        if found is not None:
            return notice["pid"], int(found["pr"]), found["sha"], state
    return None


def _delivered_keys(trace: list[dict[str, Any]]) -> set[str]:
    """Every fact key the trace shows delivered, or delivered and later pruned."""
    keys: set[str] = set()
    for tick in trace:
        state = tick.get("state") or {}
        keys.update(state.get("sent+") or {})
        keys.update(state.get("sent-") or [])
    return keys


def _silenced_after(tick: dict[str, Any]) -> set[str]:
    """The projects silenced when the tick ended: the trace keeps the whole map."""
    return set((tick.get("state") or {}).get("silence") or {})


def _notice_projects(trace: list[dict[str, Any]]) -> list[set[str]] | None:
    """The project each tick sent a counted coordinator notice to, per tick.

    The streak of a project grows once per tick in which it received a notice, never
    more, so this is what an extra F2b notice may move. A notice made only of quota
    probes is exempt; a send this cannot read is never guessed.
    """
    per_tick: list[set[str]] = []
    for tick in trace:
        found: set[str] = set()
        for send in tick.get("sends") or []:
            if not isinstance(send, list) or len(send) != 3 or not isinstance(send[2], str):
                return None
            notice = _NOTICE.fullmatch(send[2])
            if notice is None:
                return None
            if notice["label"].split("+") != ["Q_quota_back"]:
                found.add(notice["pid"])
        per_tick.append(found)
    return per_tick


def _added_sends(old: Any, new: Any) -> list[Any] | None:
    """The sends the head added, keeping the base's in order; None when one was lost."""
    old_sends = old if isinstance(old, list) else []
    new_sends = new if isinstance(new, list) else []
    added: list[Any] = []
    index = 0
    for send in new_sends:
        if index < len(old_sends) and send == old_sends[index]:
            index += 1
        else:
            added.append(send)
    if index != len(old_sends):
        return None
    return added


def f2b_silence(
    base: list[dict[str, Any]],
    head: list[dict[str, Any]],
    evidence: tuple[list[Any], list[Any]] | None = None,
) -> bool:
    """True only when every difference is an F2b edge that outlived a silence.

    PR-F2b (§11 #5): the `F2_ci_done` row keeps its edge under every hold and deferral,
    exactly like F9's and F7's, so a CI that finished while the project was silenced —
    or in the tick that escalated it — is still news once the silence is gone. That,
    and nothing else, is what this proves, tick by tick:

    - a differing tick moves only `sends`, `state.sent+`, `state.streak` and `hechos`.
      No send is lost, and no Telegram, recover, silence, violation, status, queued
      alert or provider wait changes;
    - every send the head gained carries exactly one `F2_ci_done` fact, and the mark it
      leaves agrees with it: `f2b:<project>:pr<N>:<head>:<state>` delivered under the
      client_message_id of the send, with the head the notice prints a prefix of the
      one stored, so it is the same head and the same CI state the CI finished on;
    - the base never delivered that key in any tick, so the base is the one that lost
      the edge;
    - the notice's project was silenced after an earlier tick and is not silenced after
      the tick the notice sounds in. That silence — a `silence add`, or the one an
      escalation leaves behind — is the hold that ate the edge in the base;
    - the exact key was held in **both** runs on an earlier tick, before it sounded or
      before it only waited: the base derived that completion and held it (then lost
      it), the head derived the same one. A key neither run ever held is not this
      difference, and neither is a fact only the head derived while a project waits;
    - while the edge waits, the head derives the fact again each tick, so a silenced
      tick counts one fact more per kept key, the same way an F9 or F7 edge waits; the
      streak of a project carries the notices it received and nothing else.

    `evidence` is `(base_held, head_held)`, one list per tick with the F2b keys each run
    kept under a silence or an escalation (`replay.harness.held_f2b`). Without it
    nothing is declared: the fact a silenced tick counted is not in the trace, which
    keeps no telemetry.
    """
    if evidence is None or base == head or len(base) != len(head):
        return False
    base_held, head_held = evidence
    if not isinstance(base_held, list) or not isinstance(head_held, list):
        return False
    if len(base_held) != len(base) or len(head_held) != len(head):
        return False
    delivered = _delivered_keys(base)
    base_notices, head_notices = _notice_projects(base), _notice_projects(head)
    if base_notices is None or head_notices is None:
        return False
    sounds: set[str] = set()
    offset: Counter[str] = Counter()
    base_offset: Counter[str] = Counter()
    for index, (b, h) in enumerate(zip(base, head)):
        for project in base_notices[index]:
            base_offset[project] += 1
        for project in head_notices[index]:
            offset[project] += 1
        if b == h:
            continue
        if any(b.get(field) != h.get(field) for field in (set(b) | set(h))
               if field not in ("hechos", "sends", "state")):
            return False
        before, after = b.get("state") or {}, h.get("state") or {}
        if any(before.get(field) != after.get(field) for field in (set(before) | set(after))
               if field not in ("sent+", "streak")):
            return False
        added = _added_sends(b.get("sends"), h.get("sends"))
        if added is None:
            return False
        base_marks = before.get("sent+") or {}
        head_marks = after.get("sent+") or {}
        if base_marks.keys() - head_marks.keys():
            return False  # a delivery mark the base wrote and the head lost
        marks = {key: value for key, value in head_marks.items()
                 if base_marks.get(key) != value}
        keys_now: list[str] = []
        for send in added:
            if not isinstance(send, list) or len(send) != 3:
                return False
            _session, cid, message = send
            fact = _solo_f2b_notice(message)
            if fact is None:
                return False
            project, number, printed, state = fact
            found = [
                key for key, mark in marks.items()
                if (parsed := _F2B_KEY.fullmatch(key)) is not None
                and (parsed["pid"], int(parsed["pr"]), parsed["state"]) == (project, number, state)
                and parsed["head"].startswith(printed)
                and mark == ["sent", cid] and cid == _notice_cid(key)
            ]
            if len(found) != 1:
                return False
            key = found[0]
            if key in delivered or key in sounds or index == 0:
                return False
            silenced_before = any(project in _silenced_after(tick) for tick in head[:index])
            if not silenced_before or project in _silenced_after(h):
                return False
            # The key itself was derived and held by both runs before it sounded.
            if not _held_before(base_held, head_held, key, index):
                return False
            sounds.add(key)
            keys_now.append(key)
        if set(marks) != set(keys_now):
            return False
        held_head = set(head_held[index] or {})
        held_base = set(base_held[index] or {})
        if held_base - held_head:
            return False  # a kept edge the base held must still be kept
        newly_held = held_head - held_base
        for key in sorted(newly_held):
            parsed = _F2B_KEY.fullmatch(key)
            if parsed is None or key in delivered:
                return False
            if parsed["pid"] not in _silenced_after(h):
                return False
            # An edge that only waits (no notice yet) is evidence both runs held it on
            # an earlier tick: a fact only the head derived is no deferred completion.
            if not _held_before(base_held, head_held, key, index):
                return False
        counted = newly_held | set(keys_now)
        if (h.get("hechos") or 0) - (b.get("hechos") or 0) != len(counted):
            return False
        old = before.get("streak") or {}
        new = after.get("streak") or {}
        for project in set(old) | set(new):
            if (new.get(project, 0) - old.get(project, 0)) != offset[project] - base_offset[project]:
                return False
    return bool(sounds or _newly_held_keys(base_held, head_held))


def _held_before(base_held: list[Any], head_held: list[Any], key: str, index: int) -> bool:
    """True when both runs held this exact key on a tick before `index`."""
    return any(key in (base_held[i] or {}) and key in (head_held[i] or {}) for i in range(index))


def sticky_difference(base: list[dict[str, Any]], head: list[dict[str, Any]]) -> bool:
    """True only when every difference is the sticky nonstandard marks the base pruned.

    PR11 keeps a sticky mark forever, so after a clock jump over the 7-day TTL the
    base's `sent-` lists the `nonstd:` keys it dropped and the head's does not. The
    marks of two sessions may expire on different ticks, so every differing tick is
    checked, not only the first: each one must remove only `nonstd:` keys and add
    none, and every other field and tick must be identical.
    """
    if len(base) != len(head):
        return False
    differing = [index for index in range(len(base)) if base[index] != head[index]]
    if not differing:
        return False
    removed_any = False
    for index in differing:
        b, h = base[index], head[index]
        if any(b.get(field) != h.get(field) for field in (set(b) | set(h)) - {"state"}):
            return False
        before, after = b.get("state") or {}, h.get("state") or {}
        if any(before.get(field) != after.get(field) for field in (set(before) | set(after))
               if field != "sent-"):
            return False
        removed = set(before.get("sent-") or []) - set(after.get("sent-") or [])
        added = set(after.get("sent-") or []) - set(before.get("sent-") or [])
        if added or not removed or not all(key.startswith("nonstd:") for key in removed):
            return False
        removed_any = True
    return removed_any


def _moment(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _remember_quota_deadlines(
    deadlines: dict[tuple[str, str], datetime], waits: Any
) -> None:
    if not isinstance(waits, dict):
        return
    for project, wait in waits.items():
        if not isinstance(wait, dict):
            continue
        source_turn = wait.get("source_turn_id")
        deadline = _moment(wait.get("next_check"))
        if isinstance(source_turn, str) and deadline is not None:
            deadlines[(project, source_turn)] = deadline


def balance_priority(base: list[dict[str, Any]], head: list[dict[str, Any]]) -> bool:
    """True only when every difference is a balance wait that dropped an adopted hour.

    PR2 (`saldo-gana`): the blocker is chosen by kind first, so a balance never takes
    an hour from a newer quota failure. In the base the balance incident carries that
    hour; in the head the same incident (same source turn, kind, probe and pending
    flag) carries none and keeps the exact next touch it already had on the previous
    tick, which is earlier than the base's adopted hour. A tick may count one more
    fact when that earlier cadence makes a probe due where the base's adopted hour is
    still ahead; a silenced project holds it, so no send, Telegram, recovery, silence
    or status moves. Every other tick and field is identical. A balance incident that
    opens on the differing tick has no previous deadline to match, so this proof does
    not declare it.
    """
    if base == head or len(base) != len(head):
        return False
    head_deadlines: dict[tuple[str, str], datetime] = {}
    explained = False
    for b, h in zip(base, head):
        head_waits_now = (h.get("state") or {}).get("quota") or {}
        if b == h:
            _remember_quota_deadlines(head_deadlines, head_waits_now)
            continue
        if any(b.get(field) != h.get(field) for field in (set(b) | set(h)) - {"hechos", "state"}):
            return False
        before, after = b.get("state") or {}, h.get("state") or {}
        if any(before.get(field) != after.get(field)
               for field in (set(before) | set(after)) - {"quota"}):
            return False
        old_waits = before.get("quota") or {}
        new_waits = after.get("quota") or {}
        if not isinstance(old_waits, dict) or not isinstance(new_waits, dict):
            return False
        if set(old_waits) != set(new_waits):
            return False
        at = _moment(b.get("at"))
        if at is None:
            return False
        newly_due = 0
        changed = 0
        for project, old in old_waits.items():
            new = new_waits[project]
            if old == new:
                continue
            changed += 1
            if not (
                isinstance(old, dict)
                and isinstance(new, dict)
                and old.get("kind") == new.get("kind") == "balance"
                and old.get("resume_at") is not None
                and new.get("resume_at") is None
                and old.get("source_turn_id") == new.get("source_turn_id")
                and old.get("probe_seq") == new.get("probe_seq")
                and old.get("notice_pending") == new.get("notice_pending")
            ):
                return False
            source_turn = new.get("source_turn_id")
            previous = (
                head_deadlines.get((project, source_turn))
                if isinstance(source_turn, str)
                else None
            )
            old_next, new_next = _moment(old.get("next_check")), _moment(new.get("next_check"))
            if previous is None or new_next is None or new_next != previous:
                return False
            if old_next is None or not new_next < old_next:
                return False
            if new_next <= at < old_next:
                newly_due += 1
        if not changed:
            return False
        if (h.get("hechos") or 0) - (b.get("hechos") or 0) != newly_due:
            return False
        _remember_quota_deadlines(head_deadlines, new_waits)
        explained = True
    return explained


def _newly_held_keys(base_held: list[Any], head_held: list[Any]) -> set[str]:
    """The F2b keys the head kept that the base did not, over the whole run."""
    return {
        key
        for index, held in enumerate(head_held)
        for key in (held or {})
        if key not in (base_held[index] or {})
    }


def declared_difference(
    base: list[dict[str, Any]],
    head: list[dict[str, Any]],
    wake_evidence: tuple[list[Any], list[Any]] | None = None,
    ci_evidence: tuple[list[Any], list[Any]] | None = None,
) -> str | None:
    """Name what explains every difference between two traces, or None.

    `textos` when giving back the base's text to the sends PR-ES rewrote leaves the
    base itself; `B4` when `b4_difference` holds; `B4+textos` when B4 holds once the
    text is given back; `sticky` when the only difference is the sticky nonstandard
    marks the base pruned after the 7-day TTL (PR11); `saldo-gana` when the only
    difference is a balance wait that no longer adopts a newer quota hour (PR2);
    `dry_run_after_wake` when the one differing tick is a rehearsal that now announces
    the send the tick makes instead of the escalation the base's rehearsal showed, with
    the confirmed wake of that tick as evidence (plan §3.3); `B4-dry` when the one
    differing tick is a rehearsal that now escalates once, like the real tick (§0.1 of
    the post-audit plan); `cuota-dry` when the one differing rehearsal no longer
    announces the provider notice of a silenced project; `F2b-silencio` when every
    difference is an F2b notice whose edge outlived a silence or an escalation, with the
    F2b edges each run kept as evidence (§11 #5).
    """
    if base == head:
        return None
    restored = restore_texts(base, head)
    texts = restored != head
    if texts and restored == base:
        return "textos"
    if b4_difference(base, restored):
        return "B4+textos" if texts else "B4"
    if restored == head and sticky_difference(base, head):
        return "sticky"
    if balance_priority(base, restored):
        return "saldo-gana+textos" if texts else "saldo-gana"
    if dry_run_after_wake(base, restored, wake_evidence):
        return "dry_run_after_wake"
    if b4_dry(base, restored):
        return "B4-dry"
    if quota_silenced_dry(base, restored):
        return "cuota-dry"
    if f2b_silence(base, restored, ci_evidence):
        return "F2b-silencio+textos" if texts else "F2b-silencio"
    return None
