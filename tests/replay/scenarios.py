"""Seeded multi-tick scenarios for the replay net.

`generate(seed)` returns a `Scenario`: a list of steps, each one a clock instant, the
world changes that happened before it (`ops`), the CLI commands David ran (`cli`) and
how the tick runs (dry-run, `--only-project`). Every value is spelled out (ids,
timestamps, error texts), so the scenario is plain data: the same JSON drives the
base tree and the head tree, and its hash tells a changed generator apart from a
changed behaviour.

By default no step triggers B1-B3 (an unreadable or drifted session, a timeout on a
per-item read): those are the behaviours the redesign changes on purpose. Pass
`include_gaps=True` to add them.

All names are neutral aliases (`proj-N`, `sess-N`, `turn-N`, `sha-N`, `rpt-N`,
`run-N`, `owner/repo-N`), so a recorded trace carries no real id or client name.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import random
from typing import Any, Callable

UTC = timezone.utc
START = datetime(2026, 11, 20, 8, 0, 0, tzinfo=UTC)
QUOTA_TEXT_TZ = timezone(timedelta(hours=8))
MAX_LIVE_SESSIONS = 8
FLOOD_PRS = 205  # above gh's 200 limit of the head and its 30 default of the base

CUT_ERROR = "PromptStalled: no ACP output for 300s, provider stopped responding"
OTHER_ERROR = "tool call failed: exit status 2"


@dataclass(frozen=True)
class Scenario:
    seed: int
    include_gaps: bool
    steps: tuple[dict[str, Any], ...]
    features: frozenset[str]

    def to_json(self) -> str:
        return json.dumps(
            {"seed": self.seed, "include_gaps": self.include_gaps, "steps": list(self.steps)},
            sort_keys=True,
            separators=(",", ":"),
        )

    def sha256(self) -> str:
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()

    def with_offline_at(self, index: int) -> Scenario:
        """The same scenario with AO down for tick `index`: that tick saves nothing."""
        steps = [dict(step) for step in self.steps]
        if 0 <= index < len(steps):
            steps[index] = {**steps[index], "ops": [*steps[index]["ops"], {"op": "daemon", "offline": True}]}
            if index + 1 < len(steps):
                nxt = steps[index + 1]
                steps[index + 1] = {**nxt, "ops": [{"op": "daemon", "offline": False}, *nxt["ops"]]}
        return Scenario(self.seed, self.include_gaps, tuple(steps), self.features | {"forced_offline"})


def _iso(instant: datetime) -> str:
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Generator:
    def __init__(self, seed: int, include_gaps: bool) -> None:
        self.rng = random.Random(seed)
        self.include_gaps = include_gaps
        self.now = START + timedelta(minutes=self.rng.randrange(0, 600))
        self.counters: dict[str, int] = {}
        self.projects: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.prs: dict[tuple[str, int], dict[str, Any]] = {}
        self.silenced: set[str] = set()
        self.telegram_failing = False
        self.flooded: list[str] = []
        self.features: set[str] = set()
        self.ops: list[dict[str, Any]] = []
        self.cli: list[list[str]] = []
        self.next_step_ops: list[dict[str, Any]] = []
        # Multi-step episodes: callables run on a later step, on sessions random events skip.
        self.scripts: dict[int, list[Callable[[], None]]] = {}
        self.scripted: set[str] = set()
        self.step_index = 0

    # -- helpers -----------------------------------------------------------------

    def alias(self, kind: str) -> str:
        self.counters[kind] = self.counters.get(kind, 0) + 1
        return f"{kind}-{self.counters[kind]}"

    def ago(self, seconds: int) -> str:
        return _iso(self.now - timedelta(seconds=seconds))

    def emit(self, op: dict[str, Any], feature: str | None = None) -> None:
        self.ops.append(op)
        if feature:
            self.features.add(feature)

    def live(self, role: str, *, project: str | None = None) -> list[str]:
        return [
            sid
            for sid, s in self.sessions.items()
            if s["live"] and s["role"] == role and sid not in self.scripted
            and (project is None or s["project"] == project)
        ]

    def pick(self, items: list[Any]) -> Any:
        return self.rng.choice(items) if items else None

    # -- world building ----------------------------------------------------------

    def add_project(self) -> str:
        pid = self.alias("proj")
        repo_url: str | None = None
        repo: str | None = None
        roll = self.rng.random()
        existing = [p["repo"] for p in self.projects.values() if p["repo"]]
        if existing and roll < 0.15:
            repo = self.pick(existing)
        elif roll < 0.8:
            repo = f"owner/{self.alias('repo')}"
        if repo is not None:
            repo_url = f"https://github.com/{repo}"
        model = self.pick([None, "deepseek/deepseek-chat", "opencode/kimi-k2"])
        self.projects[pid] = {"repo": repo, "orch": None, "next_pr": self.rng.randrange(1, 900)}
        self.emit({"op": "project", "id": pid, "repo": repo_url, "worker_model": model,
                   "orchestrator_model": self.pick([None, "deepseek/deepseek-chat"])})
        return pid

    def add_session(self, pid: str, role: str, *, running: bool, last_seconds_ago: int) -> str:
        sid = self.alias("sess")
        turn = self.alias("turn")
        started = self.ago(last_seconds_ago + 40)
        last = self.ago(last_seconds_ago)
        self.sessions[sid] = {"project": pid, "role": role, "live": True, "prs": [],
                              "running": turn if running else None,
                              "activity": "active" if running else "idle"}
        self.emit({"op": "session", "id": sid, "project": pid, "role": role,
                   "activity": "active" if running else "idle", "at": last})
        self.emit({"op": "turn", "session": sid, "id": turn,
                   "state": "running" if running else "completed",
                   "requested": started, "started": started,
                   "completed": None if running else last, "error": None})
        self.emit({"op": "entry", "session": sid, "turn": turn, "at": last})
        if role == "orchestrator":
            self.projects[pid]["orch"] = sid
        return sid

    def setup(self) -> None:
        for _ in range(self.rng.choice([1, 2, 2, 3])):
            pid = self.add_project()
            self.add_session(pid, "orchestrator", running=False, last_seconds_ago=1800)
            for _ in range(self.rng.randint(1, 3)):
                running = self.rng.random() < 0.5
                self.add_session(pid, "worker", running=running,
                                 last_seconds_ago=self.rng.randrange(30, 1200))

    # -- events ------------------------------------------------------------------

    def finish(self, sid: str, state: str, *, seconds_ago: int, error: str | None,
               activity: str) -> None:
        s = self.sessions[sid]
        completed = self.ago(seconds_ago)
        self.emit({"op": "finish", "session": sid, "turn": s["running"], "state": state,
                   "completed": completed, "error": error, "activity": activity})
        if error is None:
            self.emit({"op": "entry", "session": sid, "turn": s["running"], "at": completed})
        s["running"] = None
        s["activity"] = activity

    def start(self, sid: str, *, seconds_ago: int) -> None:
        s = self.sessions[sid]
        turn = self.alias("turn")
        started = self.ago(seconds_ago)
        self.emit({"op": "turn", "session": sid, "id": turn, "state": "running",
                   "requested": started, "started": started, "completed": None, "error": None})
        self.emit({"op": "entry", "session": sid, "turn": turn, "at": self.ago(max(seconds_ago - 5, 0))})
        self.emit({"op": "activity", "session": sid, "activity": "active"})
        s["running"] = turn
        s["activity"] = "active"

    def ev_worker_finish(self) -> bool:
        sid = self.pick([w for w in self.live("worker") if self.sessions[w]["running"]])
        if sid is None:
            return False
        self.finish(sid, "completed", seconds_ago=self.rng.randrange(5, 50), error=None, activity="idle")
        self.features.add("turn_completed")
        return True

    def ev_worker_start(self) -> bool:
        sid = self.pick([w for w in self.live("worker") if not self.sessions[w]["running"]])
        if sid is None:
            return False
        self.start(sid, seconds_ago=self.rng.randrange(10, 50))
        self.features.add("turn_started")
        return True

    def ev_worker_progress(self) -> bool:
        sid = self.pick([w for w in self.live("worker") if self.sessions[w]["running"]])
        if sid is None:
            return False
        self.emit({"op": "entry", "session": sid, "turn": self.sessions[sid]["running"],
                   "at": self.ago(self.rng.randrange(1, 20))}, "progress")
        return True

    def ev_worker_cut(self) -> bool:
        sid = self.pick([w for w in self.live("worker") if self.sessions[w]["running"]])
        if sid is None:
            return False
        cut_ago = self.rng.randrange(10, 60)
        successor = self.rng.random() < 0.6
        self.finish(sid, "failed", seconds_ago=cut_ago, error=CUT_ERROR,
                    activity="active" if successor else "idle")
        if successor:
            self.start(sid, seconds_ago=max(cut_ago - 5, 1))
        self.features.add("cut")
        return True

    def quota_error(self) -> tuple[str, str]:
        roll = self.rng.random()
        if roll < 0.4:
            hours = self.rng.choice([-1, 0.25, 0.5, 1, 1.5])
            reset = (self.now + timedelta(hours=hours)).astimezone(QUOTA_TEXT_TZ)
            return ("quota_with_time",
                    "provider.quota: usage limit reached for 5 hour window, "
                    f"reset at {reset.strftime('%Y-%m-%d %H:%M:%S')}")
        if roll < 0.75:
            named = self.rng.random() < 0.5
            return ("balance", ("deepseek: " if named else "") + "402 - Insufficient Balance")
        return ("quota_unknown", "provider.quota: usage limit reached")

    def ev_quota(self) -> bool:
        kind, error = self.quota_error()
        workers = [w for w in self.live("worker") if self.sessions[w]["running"]]
        if workers and self.rng.random() < 0.85:
            sid = self.pick(workers)
            self.finish(sid, "failed", seconds_ago=self.rng.randrange(10, 90), error=error,
                        activity="idle")
            self.features.add(kind)
            return True
        orch = self.pick(self.live("orchestrator"))
        if orch is None:
            return False
        turn = self.alias("turn")
        self.emit({"op": "turn", "session": orch, "id": turn, "state": "failed",
                   "requested": self.ago(70), "started": self.ago(70),
                   "completed": self.ago(20), "error": error}, kind)
        self.features.add("quota_orchestrator")
        return True

    def ev_cut_while_busy(self) -> bool:
        """The 2026-11-24 case: AO cuts a turn while the coordinator is busy, the
        worker's window scrolls past the cut (or the worker ends), and only the
        remembered cut can still tell the coordinator once it is free."""
        workers = [w for w in self.live("worker") if self.sessions[w]["running"]]
        sid = self.pick(workers)
        orch = self.projects[self.sessions[sid]["project"]]["orch"] if sid else None
        if sid is None or orch is None or orch in self.scripted or self.sessions[orch]["running"]:
            return False
        if not self.sessions[orch]["live"]:
            return False
        self.start(orch, seconds_ago=50)
        self.finish(sid, "failed", seconds_ago=40, error=CUT_ERROR, activity="active")
        self.start(sid, seconds_ago=35)
        self.scripted |= {sid, orch}
        terminate = self.rng.random() < 0.3

        def scroll() -> None:
            if terminate:
                self.emit({"op": "terminate", "session": sid, "status": "exited", "at": self.ago(20)})
                self.sessions[sid]["live"] = False
                self.sessions[sid]["running"] = None
            else:
                self.finish(sid, "completed", seconds_ago=30, error=None, activity="idle")
                self.start(sid, seconds_ago=20)

        def free() -> None:
            if self.sessions[orch]["live"] and self.sessions[orch]["running"]:
                self.finish(orch, "completed", seconds_ago=10, error=None, activity="idle")
            self.scripted -= {sid, orch}

        self.scripts.setdefault(self.step_index + 1, []).append(scroll)
        self.scripts.setdefault(self.step_index + 2, []).append(free)
        self.features.add("cut_while_busy")
        return True

    def ev_other_failure(self) -> bool:
        sid = self.pick([w for w in self.live("worker") if self.sessions[w]["running"]])
        if sid is None:
            return False
        self.finish(sid, "failed", seconds_ago=30, error=OTHER_ERROR, activity="idle")
        self.features.add("other_failure")
        return True

    def ev_new_worker(self) -> bool:
        if len([s for s in self.sessions.values() if s["live"]]) >= MAX_LIVE_SESSIONS:
            return False
        pid = self.pick(list(self.projects))
        self.add_session(pid, "worker", running=self.rng.random() < 0.7,
                         last_seconds_ago=self.rng.randrange(5, 60))
        self.features.add("new_worker")
        return True

    def ev_terminate_worker(self) -> bool:
        sid = self.pick(self.live("worker"))
        if sid is None:
            return False
        s = self.sessions[sid]
        status = "merged" if s["prs"] and self.rng.random() < 0.6 else "exited"
        self.emit({"op": "terminate", "session": sid, "status": status, "at": self.ago(15)},
                  "worker_terminated")
        s["live"] = False
        s["running"] = None
        return True

    def ev_orch_respond(self) -> bool:
        sid = self.pick(self.live("orchestrator"))
        if sid is None:
            return False
        s = self.sessions[sid]
        if s["running"]:
            self.finish(sid, "completed", seconds_ago=self.rng.randrange(2, 20), error=None,
                        activity="idle")
        else:
            turn = self.alias("turn")
            req = self.rng.randrange(25, 55)
            done = self.rng.randrange(1, 20)
            self.emit({"op": "turn", "session": sid, "id": turn, "state": "completed",
                       "requested": self.ago(req), "started": self.ago(req),
                       "completed": self.ago(done), "error": None})
            self.emit({"op": "entry", "session": sid, "turn": turn, "at": self.ago(done)})
            self.emit({"op": "activity", "session": sid, "activity": "idle"})
            s["activity"] = "idle"
        self.features.add("orch_turn")
        return True

    def ev_orch_busy(self) -> bool:
        sid = self.pick([o for o in self.live("orchestrator") if not self.sessions[o]["running"]])
        if sid is None:
            return False
        self.start(sid, seconds_ago=30)
        self.features.add("orch_busy")
        return True

    def ev_orch_waiting(self) -> bool:
        sid = self.pick([o for o in self.live("orchestrator") if not self.sessions[o]["running"]])
        if sid is None:
            return False
        self.emit({"op": "activity", "session": sid, "activity": "waiting_input"}, "waiting_input")
        self.sessions[sid]["activity"] = "waiting_input"
        return True

    def ev_orch_terminate(self) -> bool:
        sid = self.pick(self.live("orchestrator"))
        if sid is None:
            return False
        self.emit({"op": "terminate", "session": sid, "status": "exited", "at": self.ago(10)},
                  "orch_terminated")
        self.sessions[sid]["live"] = False
        self.projects[self.sessions[sid]["project"]]["orch"] = None
        return True

    def ev_new_orch(self) -> bool:
        pid = self.pick([p for p, info in self.projects.items() if info["orch"] is None])
        if pid is None:
            return False
        self.add_session(pid, "orchestrator", running=False, last_seconds_ago=20)
        self.features.add("orch_new")
        return True

    def ev_pr_open(self) -> bool:
        candidates = [w for w in self.live("worker")
                      if self.projects[self.sessions[w]["project"]]["repo"] and len(self.sessions[w]["prs"]) < 2]
        sid = self.pick(candidates)
        if sid is None:
            return False
        pid = self.sessions[sid]["project"]
        repo = self.projects[pid]["repo"]
        number = self.projects[pid]["next_pr"]
        self.projects[pid]["next_pr"] += 1
        while (repo, number) in self.prs:
            number += 1
        sha = self.alias("sha")
        self.prs[(repo, number)] = {"sha": sha, "ci": "pending", "owner": sid}
        self.sessions[sid]["prs"].append(number)
        self.emit({"op": "pr_open", "repo": repo, "number": number, "sha": sha,
                   "session": sid, "at": self.ago(20)}, "pr_open")
        return True

    def ev_pr_change(self) -> bool:
        key = self.pick(sorted(self.prs))
        if key is None:
            return False
        repo, number = key
        pr = self.prs[key]
        roll = self.rng.random()
        if pr["ci"] == "pending" and roll < 0.75:
            pr["ci"] = "passing" if self.rng.random() < 0.6 else "failing"
            self.emit({"op": "pr_ci", "repo": repo, "number": number, "ci": pr["ci"],
                       "sha": pr["sha"], "at": self.ago(10)}, "ci_done")
        elif roll < 0.85:
            del self.prs[key]
            self.emit({"op": "pr_close", "repo": repo, "number": number}, "pr_close")
        else:
            pr["sha"] = self.alias("sha")
            pr["ci"] = "pending"
            self.emit({"op": "pr_ci", "repo": repo, "number": number, "ci": "pending",
                       "sha": pr["sha"], "at": self.ago(10)}, "pr_push")
        return True

    def ev_review(self) -> bool:
        key = self.pick(sorted(k for k, pr in self.prs.items() if self.sessions[pr["owner"]]["live"]))
        if key is None:
            return False
        repo, number = key
        pr = self.prs[key]
        status, verdict = self.pick([("running", None), ("pending", None), ("failed", None),
                                     ("cancelled", None), ("completed", "approved"),
                                     ("complete", "approved"), ("complete", "changes_requested")])
        if verdict == "approved" and pr["ci"] == "pending" and self.rng.random() < 0.7:
            pr["ci"] = "passing"
            self.emit({"op": "pr_ci", "repo": repo, "number": number, "ci": "passing",
                       "sha": pr["sha"], "at": self.ago(30)}, "ci_done")
        self.emit({"op": "review", "session": pr["owner"], "pr": number, "run": self.alias("run"),
                   "status": status, "verdict": verdict,
                   "sha": pr["sha"] if self.rng.random() < 0.9 else self.alias("sha"),
                   "at": self.ago(self.rng.randrange(5, 120))}, f"review_{status}")
        return True

    def ev_report(self) -> bool:
        workers = [sid for sid, s in self.sessions.items() if s["role"] == "worker"]
        sid = self.pick(workers)
        if sid is None:
            return False
        state = "checkpoint" if self.rng.random() < 0.15 else self.pick(["done", "needs_input", "stuck"])
        self.emit({"op": "report", "id": self.alias("rpt"), "session": sid,
                   "project": self.sessions[sid]["project"], "state": state,
                   "at": self.ago(self.rng.randrange(5, 50))}, f"report_{state}")
        return True

    def ev_send_failure(self) -> bool:
        outcomes = self.pick([["fail"], ["lost"], ["fail", "fail"], ["lost", "fail"], ["lost", "lost"]])
        self.emit({"op": "send_outcomes", "outcomes": outcomes})
        self.features.update(f"send_{o}" for o in outcomes)
        return True

    def ev_telegram(self) -> bool:
        self.telegram_failing = not self.telegram_failing
        self.emit({"op": "telegram", "failing": self.telegram_failing},
                  "telegram_fail" if self.telegram_failing else "telegram_back")
        return True

    def ev_daemon_offline(self) -> bool:
        self.emit({"op": "daemon", "offline": True}, "daemon_offline")
        self.next_step_ops.append({"op": "daemon", "offline": False})
        return True

    def ev_gh_failure(self) -> bool:
        repo = self.pick(sorted({p["repo"] for p in self.projects.values() if p["repo"]}))
        if repo is None:
            return False
        self.emit({"op": "gh", "repo": repo, "failing": True}, "gh_fail")
        self.next_step_ops.append({"op": "gh", "repo": repo, "failing": False})
        return True

    def ev_gh_flood(self) -> bool:
        """A repo with more open PRs than one `gh pr list` page returns (B7)."""
        repo = self.pick(sorted({p["repo"] for p in self.projects.values() if p["repo"]} - set(self.flooded)))
        if repo is None:
            return False
        self.flooded.append(repo)
        self.emit({"op": "gh_flood", "repo": repo, "count": FLOOD_PRS, "first": 5000,
                   "at": self.ago(60)}, "gh_flood")
        self.next_step_ops.append({"op": "gh_unflood", "repo": repo, "first": 5000})
        return True

    def ev_silence(self) -> bool:
        pid = self.pick(sorted(self.projects))
        if pid in self.silenced or (self.rng.random() < 0.35):
            self.cli.append(["silence", "rm", pid])
            self.silenced.discard(pid)
            self.features.add("silence_rm")
        else:
            self.cli.append(["silence", "add", pid, "--reason", "manual"])
            self.silenced.add(pid)
            self.features.add("silence_add")
        return True

    def ev_wide_window(self) -> bool:
        sid = self.pick(self.live("worker") + self.live("orchestrator"))
        if sid is None:
            return False
        self.emit({"op": "wide_window", "session": sid, "on": self.rng.random() < 0.7}, "wide_window")
        return True

    # B1-B3 triggers, only with include_gaps.
    def ev_gap(self) -> bool:
        sid = self.pick(self.live("worker"))
        if sid is None:
            return False
        kind = self.pick(["unknown_role", "missing_activity", "unknown_activity", "vanished",
                          "review_timeout", "session_get_failed"])
        if kind == "unknown_role":
            self.emit({"op": "raw", "session": sid, "field": "role", "value": "reviewer"})
        elif kind == "missing_activity":
            self.emit({"op": "raw", "session": sid, "field": "activity", "value": None})
        elif kind == "unknown_activity":
            self.emit({"op": "raw", "session": sid, "field": "activity", "value": "thinking"})
        elif kind == "vanished":
            self.emit({"op": "fault", "prefix": ["session", "get", sid], "returncode": 1,
                       "stderr": f"session not found: {sid}", "count": 2})
        elif kind == "review_timeout":
            self.emit({"op": "fault", "prefix": ["review", "ls", sid], "returncode": 124,
                       "stderr": "", "count": 1})
        else:
            self.emit({"op": "fault", "prefix": ["session", "get", sid], "returncode": 1,
                       "stderr": "internal error", "count": 1})
        if kind in ("unknown_role", "missing_activity", "unknown_activity"):
            self.next_step_ops.append({"op": "raw_clear", "session": sid})
        self.features.add(f"gap_{kind}")
        return True

    # -- the loop ----------------------------------------------------------------

    def advance_clock(self) -> None:
        roll = self.rng.random()
        if roll < 0.035:
            self.now += timedelta(days=7, hours=self.rng.randrange(1, 30))
            self.features.add("jump_over_7_days")
        elif roll < 0.10:
            self.now += timedelta(minutes=self.rng.randrange(130, 200))
            self.features.add("jump_hours")
        elif roll < 0.13:
            # 2 to 6 days: marks must outlive this (they expire at 7), so a TTL that
            # shrinks shows up as resends. One rng draw, like the branch it was carved from.
            self.now += timedelta(hours=self.rng.randrange(48, 145))
            self.features.add("jump_days")
        elif roll < 0.35:
            self.now += timedelta(minutes=self.rng.randrange(2, 7))
        else:
            self.now += timedelta(seconds=60)

    def events(self) -> list[tuple[Callable[[], bool], int]]:
        menu: list[tuple[Callable[[], bool], int]] = [
            (self.ev_worker_finish, 10), (self.ev_worker_start, 8), (self.ev_worker_progress, 7),
            (self.ev_worker_cut, 5), (self.ev_cut_while_busy, 3), (self.ev_quota, 4), (self.ev_other_failure, 1),
            (self.ev_new_worker, 4), (self.ev_terminate_worker, 3), (self.ev_orch_respond, 25),
            (self.ev_orch_busy, 4), (self.ev_orch_waiting, 2), (self.ev_orch_terminate, 2),
            (self.ev_new_orch, 5), (self.ev_pr_open, 6), (self.ev_pr_change, 7), (self.ev_review, 10),
            (self.ev_report, 5), (self.ev_send_failure, 4), (self.ev_telegram, 3),
            (self.ev_daemon_offline, 1), (self.ev_gh_failure, 2), (self.ev_gh_flood, 1),
            (self.ev_silence, 3), (self.ev_wide_window, 2),
        ]
        if self.include_gaps:
            menu.append((self.ev_gap, 6))
        return menu

    def step(self, *, first: bool) -> dict[str, Any]:
        self.ops = list(self.next_step_ops)
        self.next_step_ops = []
        self.cli = []
        if first:
            self.setup()
        else:
            self.advance_clock()
            for script in self.scripts.pop(self.step_index, []):
                script()
            menu = self.events()
            for _ in range(self.rng.choice([0, 1, 1, 2, 2, 3])):
                funcs, weights = zip(*menu)
                self.rng.choices(funcs, weights=weights)[0]()
        tick: dict[str, Any] = {"dry_run": False, "only": None}
        if not first:
            roll = self.rng.random()
            if roll < 0.07:
                tick["dry_run"] = True
                self.features.add("dry_run")
            elif roll < 0.14 and len(self.projects) > 1:
                tick["only"] = [self.pick(sorted(self.projects))]
                self.features.add("only_project")
        self.step_index += 1
        return {"at": _iso(self.now), "ops": self.ops, "cli": self.cli, "tick": tick}


def generate(seed: int, *, include_gaps: bool = False, ticks: int | None = None) -> Scenario:
    gen = _Generator(seed, include_gaps)
    count = ticks if ticks is not None else gen.rng.randint(12, 18)
    steps = tuple(gen.step(first=index == 0) for index in range(count))
    return Scenario(seed=seed, include_gaps=include_gaps, steps=steps, features=frozenset(gen.features))
