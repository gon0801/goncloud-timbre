#!/usr/bin/env python3
"""Redact a machine's `state.json`, `last_foto.json` and `silence.json` into fixtures.

    python3 -I tools/redact_state.py <state_dir> <out_dir> machine-mac

Project, session, turn, report, run and SHA ids become stable aliases (`proj-N`,
`sess-N`, `turn-N`, `rpt-N`, `run-N`, `sha-N`, `id-N`), repos become `owner/repo-N`,
the machine becomes the alias given, and every free text becomes `<redactado>`.
Container types, dates, numbers and enum values stay. `client_message_id` is
recomputed from the redacted key with Timbre's formula (`sha256(key)[:24]`), so the
fixture keeps the invariant the code relies on.

Two checks run on the output in memory, before anything is written; if either
fails, nothing is written and the rejected values are never printed:
- leaks: no original project, session or repo id and no machine name survives;
- neutrality: every text leaf and every data key matches `is_neutral` (the same
  rule `tests/test_fixtures_neutral.py` enforces on `tests/fixtures/state/`).

A key prefix the tool does not know stops it instead of being redacted blind.
Exit 0 clean, 1 on a leak or a non-neutral value. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

TEXT_FIELDS = frozenset({"summary", "text", "error_excerpt", "nota", "detail", "last_step", "error",
                         "activity_detail", "reason"})
PROJECT_FIELDS = frozenset({"project_id", "projectId"})
SESSION_FIELDS = frozenset({"session_id", "source_session_id", "orch_id", "orchestrator_id"})
TURN_FIELDS = frozenset({"source_turn_id", "turn_id", "wake_turn_id"})
SHA_FIELDS = frozenset({"head_sha", "target_sha"})
ID_KIND_BY_PARENT = {"last_turn": "turn", "open_turn": "turn", "failed_turns": "turn",
                     "completed_turns": "turn", "pending_reports": "rpt", "closure": "id"}
FILES = ("state.json", "last_foto.json", "silence.json")

# Segment kinds of each fact-key prefix, in c46fabe's formats. None keeps the segment.
KEY_LAYOUT: dict[str, tuple[str | None, ...]] = {
    "f1": (None, "proj", "sess", None), "f6": (None, "proj", "sess", None),
    "f7": (None, "proj", "sess", "turn"), "f8": (None, "proj", "sess", "rpt"),
    "f9": (None, "proj", "sess"), "f4": (None, "proj", "sess", None),
    "f10": (None, "proj", "sess", "turn"), "f11": (None, "proj", "sess", "id"),
    "f12": (None, "proj", "sess", None),
    "f2a": (None, "proj", None, "sha"), "f2b": (None, "proj", None, "sha", None),
    "f3a": (None, "proj", None, "run"), "f3b": (None, "proj", None, "run"),
    "f5": (None, "proj", None), "f5o": (None, "proj", None),
    "qback": (None, "proj", "turn", None), "quota_enter": (None, "proj", "turn"),
    "rate_cap": (None, "proj", None), "escalate_cap": (None, "proj", None),
    "escalate_unresponsive": (None, "proj", None),
    "nonstd": (None, "machine", "sess", None, None), "cli_drift": (None, "machine", None, "cmd"),
}
# Prefixes whose last segment is a timestamp (it has ':' of its own).
TIMESTAMP_TAIL = frozenset({"f1", "f6", "f12", "f5", "f5o", "rate_cap", "escalate_cap", "escalate_unresponsive"})
CMD_WORDS = frozenset({"ao", "gh", "session", "get", "ls", "review", "project", "status", "pr", "list", "send"})

# -- neutrality ------------------------------------------------------------------------

ISO_DATE = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z"
_ALIAS = r"(?:proj|sess|turn|sha|rpt|run|id|repo)-\d+"
_TOKEN = re.compile(
    rf"^(?:{_ALIAS}|machine-[a-z]+|owner/repo-\d+|<redactado>|{ISO_DATE}|\d+(?:\.\d+)*|[0-9a-f]{{24}}|pr\d+)$"
)
ENUM_VALUES = frozenset({
    # activity, role, session status, turn and report states, PR state, CI, review
    "active", "idle", "exited", "waiting_input", "unknown", "orchestrator", "worker",
    "working", "merged", "mergeable", "pr_open", "terminated", "needs_input", "done", "stuck",
    "completed", "failed", "running", "queued", "recovered", "checkpoint", "OPEN",
    "answered", "unanswered",
    "passing", "failing", "pending", "none", "complete", "cancelled", "ineligible",
    # delivery marks, targets, alert kinds, quota kinds and labels
    "sent", "pending_send", "david", "F1_worker_idle", "F2_pr_approved", "F2_ci_done",
    "F3_review_cancelled", "F3_review_stalled", "F4_orch_terminated", "F5_stalled_2h",
    "F6_worker_hung", "F7_turn_cut", "F8_worker_report", "F9_worker_new", "Q_quota_back",
    "F10_worker_dead", "F11_project_closed", "F12_worker_no_push", "closed", "reopened",
    "cli_contract_error", "escalated_cap", "escalated_unresponsive", "quota_wait",
    "rate_limited", "waiting_input_activity", "unknown_activity", "retry",
    "quota_with_time", "balance", "UTC+8", "sin hora", "manual", "orch_unresponsive_2_alerts",
    "DeepSeek", "OpenCode",
})
KEY_WORDS = frozenset(KEY_LAYOUT) | CMD_WORDS | frozenset({
    "--json", "-a", "--include-terminated", "--transcript", "--cap", "waiting_input", "unknown",
    "passing", "failing", "pending",
})
# Schema field names allowed as dict keys (data keys are checked like leaves).
FIELD_NAMES = frozenset({
    "activity", "activity_detail", "ao_version", "captured_at", "ci_state", "client_message_id",
    "closure", "completed_at", "completed_turns", "covered", "covered_idle", "created_at",
    "declared_at", "entries", "error",
    "failed_gh_repos", "failed_turns", "f1_baseline", "gh_errors", "github_repo", "head_sha", "hourly_sends",
    "id", "idle_at", "ignored_failed_turns", "is_terminated", "kind", "last_activity_at",
    "last_alert_check", "last_entry_at", "last_step", "last_turn", "last_turn_asked_at",
    "last_turn_reply", "machine", "nonstd", "nota",
    "notified_nonstandard", "number", "open_prs", "open_turn", "orch_id", "orch_last_at",
    "pending_cuts", "pending_david_alerts", "pending_reports", "pr_numbers", "progress",
    "progress_covers_turn", "progress_readable", "project_id", "projects", "quota_wait",
    "reports_error", "reviews", "role", "schema_version", "sent_keys", "session_id", "sessions",
    "started_at", "state", "status", "sticky", "target", "turn_id", "unanswered_streak", "updated_at",
    "version", "wake_turn_id", "fact_key", "text", "queued_at", "reason", "since", "summary",
    "detected_at", "cut_at", "orchestrator_id", "source_session_id", "source_turn_id", "resume_at",
    "next_check", "seen_turn_ids", "probe_seq", "resume_source", "notice_pending", "provider",
    "default_provider", "tz_label", "error_excerpt", "david_notified_at", "recover_failures",
    "pr_number", "target_sha", "run_id", "verdict", "event_at", "detail",
})


def is_neutral(value: str) -> bool:
    """True for an alias, a date, a number, a 24-hex id, a known enum, or a key made of those."""
    if value == "" or value in ENUM_VALUES or _TOKEN.match(value):
        return True
    rest = re.sub(ISO_DATE, " ", value)
    pieces = [p for p in re.split(r"[:\s]+", rest) if p]
    return bool(pieces) and all(p in KEY_WORDS or p in ENUM_VALUES or _TOKEN.match(p) for p in pieces)


def neutral_violations(obj: Any, path: str = "$", *, show_values: bool = True) -> list[str]:
    """Every text leaf or data key that is not neutral, with its JSON path.

    With `show_values=False` the rejected value never appears, not even as a segment of
    a later path: that is what the tool prints, since the value is what is being hidden.
    """
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            neutral = key in FIELD_NAMES or is_neutral(key)
            shown = key if neutral or show_values else "<rechazada>"
            if not neutral:
                found.append(f"{path} key {key!r}" if show_values else f"{path} key <rechazada>")
            found.extend(neutral_violations(value, f"{path}.{shown}", show_values=show_values))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            found.extend(neutral_violations(value, f"{path}[{index}]", show_values=show_values))
    elif isinstance(obj, str) and not is_neutral(obj):
        found.append(f"{path} = {obj!r}" if show_values else f"{path} = <rechazado>")
    return found


# -- redaction -------------------------------------------------------------------------


def client_message_id(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


class Redactor:
    def __init__(self, machine_alias: str) -> None:
        self.machine_alias = machine_alias
        self.maps: dict[str, dict[str, str]] = {}
        self.machines: set[str] = set()

    def alias(self, kind: str, value: str) -> str:
        table = self.maps.setdefault(kind, {})
        if value not in table:
            table[value] = f"{kind}-{len(table) + 1}"
        return table[value]

    def known(self, token: str) -> str | None:
        for kind in ("proj", "sess"):
            if token in self.maps.get(kind, {}):
                return self.maps[kind][token]
        return None

    def repo_alias(self, repo: str) -> str:
        """`failed_gh_repos` lists repos lowercased; reuse the alias of the same repo."""
        for original, alias in self.maps.get("repo", {}).items():
            if original.lower() == repo.lower():
                return alias
        return self.alias("repo", repo)

    def session(self, token: str) -> str:
        return self.known(token) or self.alias("sess", token)

    def collect(self, state: dict[str, Any], foto: dict[str, Any] | None) -> None:
        """Number projects and sessions in a fixed order before anything is rewritten."""
        foto = foto or {}
        for project in foto.get("projects", []):
            self.alias("proj", project["id"])
        for session in foto.get("sessions", []):
            self.alias("proj", session["project_id"])
            self.alias("sess", session["id"])
        for table in ("quota_wait", "unanswered_streak", "last_alert_check", "ignored_failed_turns"):
            for pid in state.get(table, {}):
                self.alias("proj", pid)
        if foto.get("machine"):
            self.machines.add(foto["machine"])
        for key in state.get("sent_keys", {}):
            if key.startswith(("cli_drift:", "nonstd:")):
                self.machines.add(key.split(":")[1])

    def command(self, cmd: str) -> str:
        words = []
        for word in cmd.split(" "):
            keep = word in CMD_WORDS or word.startswith("-") or word.isdigit()
            words.append(word if keep else self.session(word))
        return " ".join(words)

    def key(self, key: str) -> str:
        prefix = key.split(":", 1)[0]
        layout = KEY_LAYOUT.get(prefix)
        if layout is None:
            raise SystemExit(f"unknown key prefix, not redacted blind: {prefix!r}")
        if prefix == "cli_drift":
            parts = key.split(":", 3)
        elif prefix in TIMESTAMP_TAIL:
            head, tail = key.split(":", 2)[:2], key.split(":", 2)[2]
            if prefix in ("f1", "f6", "f12"):
                sess, stamp = tail.split(":", 1)
                parts = [*head, sess, stamp]
            else:
                parts = [*head, tail]
        else:
            parts = key.split(":")
        out = []
        for index, part in enumerate(parts):
            kind = layout[index] if index < len(layout) else None
            if kind == "machine":
                out.append(self.machine_alias)
            elif kind == "cmd":
                out.append(self.command(part))
            elif kind == "sess":
                out.append(self.session(part))
            elif kind in ("proj", "turn", "rpt", "run", "sha", "id"):
                out.append(self.alias(kind, part))
            else:
                out.append(part)
        return ":".join(out)

    def walk(self, obj: Any, parent: str = "") -> Any:
        if isinstance(obj, list):
            return [self.walk(item, parent) for item in obj]
        if isinstance(obj, str) and parent == "ignored_failed_turns":
            return self.alias("turn", obj)
        if not isinstance(obj, dict):
            return obj
        out: dict[str, Any] = {}
        for key, value in obj.items():
            new_key = self.key(key) if ":" in key else (self.known(key) or key)
            if key in TEXT_FIELDS and isinstance(value, str):
                out[new_key] = "<redactado>" if value else value
            elif key in PROJECT_FIELDS and isinstance(value, str):
                out[new_key] = self.alias("proj", value)
            elif key in SESSION_FIELDS and isinstance(value, str):
                out[new_key] = self.alias("sess", value)
            elif key == "id" and isinstance(value, str):
                # A turn or a report gets the alias its fact keys use (f7, f8, qback),
                # so the same id never becomes two names.
                kind = ID_KIND_BY_PARENT.get(parent)
                out[new_key] = self.alias(kind, value) if kind else (self.known(value) or self.alias("id", value))
            elif key in SHA_FIELDS and isinstance(value, str):
                out[new_key] = self.alias("sha", value)
            elif key == "run_id" and isinstance(value, str):
                out[new_key] = self.alias("run", value)
            elif key in TURN_FIELDS and isinstance(value, str):
                out[new_key] = self.alias("turn", value)
            elif key == "github_repo" and isinstance(value, str):
                out[new_key] = f"owner/{self.alias('repo', value)}"
            elif key == "machine" and isinstance(value, str):
                out[new_key] = self.machine_alias
            elif key == "ignored_failed_turns" and isinstance(value, dict):
                out[new_key] = {self.alias("proj", pid): [self.alias("turn", t) for t in ids]
                                for pid, ids in value.items()}
            elif key == "fact_key" and isinstance(value, str):
                out[new_key] = self.key(value)
            elif key == "gh_errors" and isinstance(value, list):
                out[new_key] = ["<redactado>" if isinstance(item, str) else item for item in value]
            elif key == "reports_error" and isinstance(value, str):
                out[new_key] = "<redactado>"
            elif key == "failed_gh_repos" and isinstance(value, list):
                out[new_key] = [f"owner/{self.repo_alias(item)}" for item in value]
            elif key == "covered" and isinstance(value, list):
                out[new_key] = [self.key(item) for item in value]
            elif key == "seen_turn_ids" and isinstance(value, list):
                out[new_key] = [self.alias("turn", item) for item in value]
            else:
                out[new_key] = self.walk(value, key)
        return out

    def originals(self) -> set[str]:
        found = {m for m in self.machines if m}
        for kind in ("proj", "sess", "repo"):
            found |= {value for value in self.maps.get(kind, {}) if len(value) >= 4}
        return found


def redact_dir(src: Path, dst: Path, machine_alias: str) -> dict[str, Any]:
    def load(name: str) -> Any:
        path = src / name
        return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else None

    state, foto, silence = (load(name) for name in FILES)
    redactor = Redactor(machine_alias)
    redactor.collect(state or {}, foto)
    outputs = {
        "state.json": redactor.walk(state) if state is not None else None,
        "last_foto.json": redactor.walk(foto) if foto is not None else None,
        "silence.json": redactor.walk(silence) if silence is not None else None,
    }
    for key, entry in (outputs["state.json"] or {}).get("sent_keys", {}).items():
        if "client_message_id" in entry:
            entry["client_message_id"] = client_message_id(key)
    texts = {name: json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
             for name, payload in outputs.items() if payload is not None}
    # Check before writing: a rejected file must never land where `git add` can pick it up.
    blob = "".join(texts.values())
    leaks = sorted(original for original in redactor.originals() if original in blob)
    violations = [f"{name}: {v}" for name, payload in outputs.items() if payload is not None
                  for v in neutral_violations(payload, show_values=False)]
    written = not leaks and not violations
    if written:
        dst.mkdir(parents=True, exist_ok=True)
        for name, text in texts.items():
            (dst / name).write_text(text, encoding="utf-8")
    return {
        "machine": machine_alias,
        "projects": len(redactor.maps.get("proj", {})),
        "sessions": len(redactor.maps.get("sess", {})),
        "leaks": len(leaks),
        "non_neutral": violations,
        "written": written,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("src", type=Path, help="state dir with state.json, last_foto.json, silence.json")
    parser.add_argument("dst", type=Path, help="output dir")
    parser.add_argument("machine", help="alias for the machine, e.g. machine-mac")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"machine-[a-z]+", args.machine):
        parser.error("the machine alias must look like machine-<letters>")
    summary = redact_dir(args.src, args.dst, args.machine)
    # The leaked values themselves are never printed: they are the data being hidden.
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 1 if summary["leaks"] or summary["non_neutral"] else 0


if __name__ == "__main__":
    sys.exit(main())
