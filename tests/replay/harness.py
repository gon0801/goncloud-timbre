"""Run a scenario against whatever `timbre` is importable and record its trace.

One trace entry per tick: what Timbre did to the outside world and the meaning of
what it left on disk. Outward actions: the `ao send` argv (session, cid, message,
without the `ao` path), the `--recover-only` argv, the text of every Telegram
attempt, the silences the tick added, and in dry-run the actions it announced.
On disk: a semantic projection of `state.json` and `silence.json` (delivery marks
with their cid, streak, silences, quota waits, queued alerts). `code_commit` and
every wall-clock or path detail stay out, so two trees with the same behaviour
produce byte-identical traces.

The entry points are public only: `timbre.run_tick`, `timbre.TickConfig` and
`timbre.cli.main`, so the harness keeps working while the internals move.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import io
import json
from pathlib import Path
from typing import Any

from replay.scenarios import FLOOD_PRS, Scenario
from support.ao_world import AoWorld, WorldFault, WorldPr, WorldProject, WorldSession

MACHINE = "machine-replay"


def _rules_of_c46fabe(timbre: Any) -> dict[str, Any]:
    """Switch off F12, a rule added after c46fabe: the net compares the old ones.

    The scenarios keep turns open for hours without a push, so F12 is right to sound in
    them and would bury a regression. A tree older than the rule has nothing to set.
    """
    if not hasattr(timbre.DetectorConfig(), "worker_no_push_seconds"):
        return {}
    return {"detector": timbre.DetectorConfig(worker_no_push_seconds=10**9)}


@dataclass(frozen=True)
class Workspace:
    root: Path

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def data_dir(self) -> Path:
        return self.root / "ao"

    @property
    def world_path(self) -> Path:
        return self.root / "world.json"


def _parse(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


# -- applying scenario ops to the world -------------------------------------------


def apply_op(world: AoWorld, op: dict[str, Any]) -> None:
    kind = op["op"]
    if kind == "project":
        world.projects[op["id"]] = WorldProject(
            id=op["id"], repo=op["repo"], worker_model=op["worker_model"],
            orchestrator_model=op["orchestrator_model"],
        )
    elif kind == "session":
        world.sessions[op["id"]] = WorldSession(
            id=op["id"], project_id=op["project"], role=op["role"], activity=op["activity"],
            last_activity_at=op["at"], updated_at=op["at"],
        )
    elif kind == "turn":
        turn: dict[str, Any] = {"id": op["id"], "state": op["state"],
                                "requestedAt": op["requested"], "startedAt": op["started"]}
        if op["completed"] is not None:
            turn["completedAt"] = op["completed"]
        if op["error"] is not None:
            turn["errorMessage"] = op["error"]
        session = world.sessions[op["session"]]
        session.turns.append(turn)
        _touch(session, op["completed"] or op["started"])
    elif kind == "finish":
        session = world.sessions[op["session"]]
        for turn in session.turns:
            if turn["id"] == op["turn"]:
                turn["state"] = op["state"]
                turn["completedAt"] = op["completed"]
                if op["error"] is not None:
                    turn["errorMessage"] = op["error"]
        session.activity = op["activity"]
        _touch(session, op["completed"])
    elif kind == "entry":
        session = world.sessions[op["session"]]
        session.entries.append({
            "sequence": len(session.entries) + 1, "createdAt": op["at"], "turnId": op["turn"],
            "role": "assistant", "kind": "message", "summary": f"paso {len(session.entries) + 1}",
        })
        _touch(session, op["at"])
    elif kind == "activity":
        world.sessions[op["session"]].activity = op["activity"]
    elif kind == "terminate":
        session = world.sessions[op["session"]]
        session.is_terminated = True
        session.status = op["status"]
        session.activity = "exited"
        session.updated_at = op["at"]
    elif kind == "pr_open":
        world.prs.append(WorldPr(repo=op["repo"], number=op["number"], head_sha=op["sha"],
                                 ci="pending", updated_at=op["at"]))
        world.sessions[op["session"]].prs.append(op["number"])
    elif kind == "pr_ci":
        for pr in world.prs:
            if pr.repo == op["repo"] and pr.number == op["number"]:
                pr.ci, pr.head_sha, pr.updated_at = op["ci"], op["sha"], op["at"]
    elif kind == "pr_close":
        world.prs = [pr for pr in world.prs if not (pr.repo == op["repo"] and pr.number == op["number"])]
    elif kind == "gh_flood":
        world.prs.extend(
            WorldPr(repo=op["repo"], number=op["first"] + i, head_sha=f"sha-flood-{i}",
                    ci="none", updated_at=op["at"])
            for i in range(op["count"])
        )
    elif kind == "gh_unflood":
        flood = range(op["first"], op["first"] + FLOOD_PRS)
        world.prs = [pr for pr in world.prs if not (pr.repo == op["repo"] and pr.number in flood)]
    elif kind == "review":
        run: dict[str, Any] = {"id": op["run"], "status": op["status"], "targetSha": op["sha"],
                               "createdAt": op["at"], "sessionId": op["session"]}
        if op["verdict"] is not None:
            run["verdict"] = op["verdict"]
        items = [r for r in world.reviews.get(op["session"], []) if r["prNumber"] != op["pr"]]
        world.reviews[op["session"]] = [*items, {"prNumber": op["pr"], "latestRun": run}]
    elif kind == "report":
        world.add_report(report_id=op["id"], session_id=op["session"], project_id=op["project"],
                         state=op["state"], created_at=op["at"])
    elif kind == "send_outcomes":
        world.send_outcomes.extend(op["outcomes"])
    elif kind == "telegram":
        world.telegram_failing = op["failing"]
    elif kind == "daemon":
        world.daemon_offline = op["offline"]
    elif kind == "gh":
        world.gh_failing = [r for r in world.gh_failing if r != op["repo"]]
        if op["failing"]:
            world.gh_failing.append(op["repo"])
    elif kind == "wide_window":
        world.sessions[op["session"]].turns_need_wide_window = op["on"]
    elif kind == "raw":
        world.sessions[op["session"]].raw_overrides[op["field"]] = op["value"]
    elif kind == "raw_clear":
        world.sessions[op["session"]].raw_overrides.clear()
    elif kind == "fault":
        world.faults.append(WorldFault(prefix=op["prefix"], returncode=op["returncode"],
                                       stderr=op["stderr"], count=op["count"]))
    else:
        raise ValueError(f"unknown scenario op: {kind!r}")


def _touch(session: WorldSession, at: str) -> None:
    if at > session.last_activity_at:
        session.last_activity_at = at
    if at > session.updated_at:
        session.updated_at = at


# -- reading what the tick left behind ----------------------------------------------


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def project_state(state_dir: Path) -> dict[str, Any]:
    """The meaning of state.json and silence.json, without timestamps of bookkeeping."""
    state = _read_json(state_dir / "state.json")
    state = state if isinstance(state, dict) else {}
    silence = _read_json(state_dir / "silence.json")
    entries = silence.get("entries", {}) if isinstance(silence, dict) else {}
    sent = {
        key: [entry.get("status"), entry.get("client_message_id")]
        for key, entry in sorted((state.get("sent_keys") or {}).items())
        if isinstance(entry, dict)
        and not entry.get("legacy_covered_idle")
        and not entry.get("legacy_nonstandard")
    }
    quota = {
        pid: {name: wait.get(name) for name in
              ("kind", "source_turn_id", "probe_seq", "next_check", "resume_at", "notice_pending")}
        for pid, wait in sorted((state.get("quota_wait") or {}).items())
        if isinstance(wait, dict)
    }
    return {
        "sent": sent,
        "streak": dict(sorted((state.get("unanswered_streak") or {}).items())),
        "silence": {pid: (e or {}).get("reason") for pid, e in sorted(entries.items())},
        "quota": quota,
        "queue": [a.get("fact_key") for a in state.get("pending_david_alerts") or [] if isinstance(a, dict)],
    }


def _flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def _split_sends(argvs: list[list[str]]) -> tuple[list[list[str]], list[list[str]]]:
    sends: list[list[str]] = []
    recovers: list[list[str]] = []
    for argv in argvs:
        session, cid = _flag(argv, "--session"), _flag(argv, "--client-message-id")
        if "--recover-only" in argv:
            recovers.append([session, cid])
        else:
            sends.append([session, cid, _flag(argv, "--message")])
    return sends, recovers


def _dry_actions(actions: tuple[dict[str, Any], ...]) -> dict[str, list[Any]]:
    """What a dry-run tick says it would do, by action, not by event name."""
    argvs: list[list[str]] = []
    telegrams: list[str] = []
    escalations: list[str] = []
    for event in actions:
        name = str(event.get("event", ""))
        if not name.startswith("dry_run_"):
            continue
        if isinstance(event.get("argv"), list):
            argvs.append([str(a) for a in event["argv"]])
        elif isinstance(event.get("text"), str):
            telegrams.append(event["text"])
        elif "escalat" in name:
            escalations.append(str(event.get("project_id")))
    sends, recovers = _split_sends(argvs)
    return {"sends": sends, "recovers": recovers, "telegrams": telegrams, "escalations": escalations}


def _compact(entry: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if v not in ([], {}, None) or k in ("status", "hechos")}


# -- running -------------------------------------------------------------------------


def run_segment(
    scenario: Scenario,
    workspace: Workspace,
    start: int,
    stop: int,
    *,
    wakes: list[list[dict[str, Any]]] | None = None,
    ci_held: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Run ticks [start, stop) of the scenario on the workspace, resuming its world.

    `wakes` is the evidence a declared rehearsal difference needs: when it is given,
    one entry per tick with the wake confirmations that tick announced (project and the
    coordinator it woke). `ci_held` is the evidence PR-F2b's declared difference needs:
    one entry per tick with the F2b keys that tick kept under a silence or an
    escalation. Both stay outside the trace, so every recorded trace keeps its bytes.
    """
    import timbre
    import timbre.cli

    workspace.root.mkdir(parents=True, exist_ok=True)
    if start > 0 and workspace.world_path.exists():
        world = AoWorld.load(workspace.world_path)
    else:
        world = AoWorld(data_dir=workspace.data_dir)
    previous = project_state(workspace.state_dir)
    traces: list[dict[str, Any]] = []
    for index in range(start, min(stop, len(scenario.steps))):
        step = scenario.steps[index]
        for op in step["ops"]:
            apply_op(world, op)
        for argv in step["cli"]:
            timbre.cli.main([*argv, "--state-dir", str(workspace.state_dir), "--json"],
                            stdout=io.StringIO())
        silence_before = project_state(workspace.state_dir)["silence"]
        marks = (len(world.sends), len(world.telegrams), len(world.violations))
        entry: dict[str, Any] = {"tick": index, "at": step["at"]}
        confirmed: list[dict[str, Any]] = []
        if step["tick"]["dry_run"]:
            entry["dry_run"] = True
        if step["tick"]["only"]:
            entry["only"] = step["tick"]["only"]
        try:
            only = step["tick"]["only"]
            report = timbre.run_tick(
                state_dir=workspace.state_dir,
                machine=MACHINE,
                runner=world,
                notifier=world.notifier,
                ao_bin="ao",
                gh_bin="gh",
                config=timbre.TickConfig(
                    dry_run=step["tick"]["dry_run"],
                    only_projects=frozenset(only) if only else None,
                    **_rules_of_c46fabe(timbre),
                ),
                now=lambda at=_parse(step["at"]): at,
            )
            entry["status"] = report.status
            entry["hechos"] = report.hechos_count
            confirmed = [
                {"project_id": action.get("project_id"), "orch_id": action.get("orch_id")}
                for action in report.actions
                if action.get("event") == "wake_confirmed"
            ]
            dry = _dry_actions(report.actions)
            held = held_f2b(report.actions)
        except Exception as exc:  # the trace shows the crash instead of hiding the rest
            entry["error"] = f"{type(exc).__name__}: {exc}"
            dry = {}
            held = {}
        sends, recovers = _split_sends(world.sends[marks[0]:])
        current = project_state(workspace.state_dir)
        entry.update({
            "sends": sends,
            "recovers": recovers,
            "telegrams": world.telegrams[marks[1]:],
            "dry": {k: v for k, v in dry.items() if v},
            "silenced": sorted([pid, reason] for pid, reason in current["silence"].items()
                               if pid not in silence_before),
            "violations": world.violations[marks[2]:],
        })
        entry["state"] = _state_delta(previous, current)
        previous = current
        traces.append(_compact(entry))
        if wakes is not None:
            wakes.append(confirmed)
        if ci_held is not None:
            ci_held.append(held)
    world.save(workspace.world_path)
    return traces


def _state_delta(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    changed = {k: v for k, v in current["sent"].items() if previous["sent"].get(k) != v}
    removed = sorted(k for k in previous["sent"] if k not in current["sent"])
    delta = {"sent+": changed, "sent-": removed}
    delta.update({name: current[name] for name in ("streak", "silence", "quota", "queue")})
    return {k: v for k, v in delta.items() if v not in ([], {})}


def held_f2b(actions: tuple[dict[str, Any], ...]) -> dict[str, str]:
    """The F2b keys this tick kept under a silence or an escalation, and the event.

    A `suppressed_silenced` or `escalated_unresponsive` event names the fact or the
    notice it held; the F2b keys inside it are the edges PR-F2b keeps alive. This is
    evidence for `tools/replay_diff.py::f2b_silence`, so it travels beside the trace
    and never inside it: a recorded trace keeps its bytes.
    """
    held: dict[str, str] = {}
    for action in actions:
        name = str(action.get("event", ""))
        key = action.get("fact_key")
        kind = str(action.get("kind") or "")
        if name not in ("suppressed_silenced", "escalated_unresponsive"):
            continue
        if not isinstance(key, str) or "F2_ci_done" not in kind:
            continue
        for part in key.split("|"):
            if part.startswith("f2b:"):
                held[part] = name
    return held


def run_scenario(scenario: Scenario, root: Path) -> list[dict[str, Any]]:
    return run_segment(scenario, Workspace(root), 0, len(scenario.steps))


def dump_trace(trace: list[dict[str, Any]]) -> str:
    """One tick per line: readable diffs in review, stable bytes for comparison."""
    return "[\n" + ",\n".join(json.dumps(t, sort_keys=True, ensure_ascii=False) for t in trace) + "\n]"
