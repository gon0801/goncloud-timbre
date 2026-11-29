"""One double for everything Timbre talks to: AO's CLI, `gh`, `ao.db` and Telegram.

`AoWorld` answers the argv Timbre builds, the way AO 0.15.x and `gh` answer it, from
a small model of projects, sessions, turns, PRs and reviews. Everything it holds is
plain JSON data, so a world can be written to disk after a tick and picked up by
another process running another tree (that is how `tools/replay_diff.py` cuts a
scenario between the base and the head).

It also covers what the three older doubles do, so the next PRs can migrate to it:

- `responses`: exact argv -> answer, checked first (what `FakeRunner` does).
- project rules kept across `ao project get` / `ao project set-config` (what
  `FakeProjectRunner` does).
- the session world of `FakeAoWorld`, plus `ao.db` as a real temporary sqlite file.

Nothing here imports Timbre at module load. `CmdResult` and `NotifyResult` come from
the `timbre` package that is importable when the double answers, so the same double
serves whichever tree a replay subprocess put first on `sys.path`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import sqlite3
from typing import Any

AO_VERSION = "0.15.3"

REPORTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL,
    delivery_state TEXT NOT NULL DEFAULT 'pending',
    available_at TIMESTAMP NOT NULL,
    settlement_deadline TIMESTAMP,
    repeat_count INTEGER NOT NULL DEFAULT 1,
    claim_token TEXT NOT NULL DEFAULT '',
    claimed_at TIMESTAMP,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    acknowledged_at TIMESTAMP,
    last_error TEXT NOT NULL DEFAULT '',
    delivery_batch_id TEXT NOT NULL DEFAULT ''
)
"""

# How many turns and entries one `ao session get --transcript N` shows. AO's window
# counts messages; a turn usually spans several, so a short window shows few turns.
NARROW_WINDOW = 60
TURNS_SHOWN_NARROW = 2
TURNS_SHOWN_WIDE = 4
ENTRIES_PER_TURN_SHOWN = 3

GH_DEFAULT_LIMIT = 30

SEND_OK = "ok"
SEND_FAIL = "fail"  # AO never got the message
SEND_LOST = "lost"  # AO got it, the reply was lost: a recover finds it

FORBIDDEN_SUBCOMMANDS = frozenset({"spawn", "kill", "merge", "automation", "restore", "delete"})


def _timbre() -> Any:
    import timbre

    return timbre


def cmd_result(returncode: int, stdout: str = "", stderr: str = "") -> Any:
    return _timbre().CmdResult(returncode, stdout, stderr)


def _ok(payload: Any) -> Any:
    return cmd_result(0, json.dumps(payload))


def ao_report_timestamp(iso_utc: str) -> str:
    """AO stores `reports.created_at` as Go prints it: '2026-11-24 17:44:15.6168078 +0000 UTC'."""
    day, clock = iso_utc.rstrip("Z").split("T")
    if "." not in clock:
        clock += ".0"
    return f"{day} {clock} +0000 UTC"


@dataclass
class WorldProject:
    id: str
    repo: str | None = None  # the URL AO stores, e.g. https://github.com/owner/repo-1
    worker_model: str | None = None
    orchestrator_model: str | None = None
    orchestrator_rules: str | None = None
    agent_rules: str | None = None


@dataclass
class WorldSession:
    id: str
    project_id: str
    role: str
    activity: str
    last_activity_at: str
    updated_at: str
    status: str = "working"
    is_terminated: bool = False
    prs: list[int] = field(default_factory=list)
    turns: list[dict[str, Any]] = field(default_factory=list)
    entries: list[dict[str, Any]] = field(default_factory=list)
    # AO 0.15.3 omits `turns` when a narrow window does not cross a turn boundary.
    turns_need_wide_window: bool = False
    # Raw overrides for the `session ls` item (`None` deletes the field): lets a
    # scenario break one session the way AO drifts, for the gap cases of B1.
    raw_overrides: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorldPr:
    repo: str  # owner/repo-N, what `gh --repo` receives
    number: int
    head_sha: str
    ci: str  # pending | passing | failing | none
    updated_at: str


@dataclass
class WorldFault:
    """Answer `rc/stdout/stderr` to the next `count` calls whose argv starts with `prefix`."""

    prefix: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    count: int = 1


class FakeTelegram:
    """The notifier: records every attempt and answers ok unless told to fail."""

    def __init__(self, world: AoWorld) -> None:
        self._world = world

    def __call__(self, text: str) -> Any:
        self._world.telegrams.append(text)
        if self._world.telegram_failing:
            return _timbre().NotifyResult(ok=False, detail="telegram no responde")
        return _timbre().NotifyResult(ok=True, detail="sent")


class AoWorld:
    """In-memory AO + gh + ao.db, answering Timbre's argv as the real tools do."""

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        ao_version: str = AO_VERSION,
        responses: dict[tuple[str, ...], Any] | None = None,
    ) -> None:
        self.ao_version = ao_version
        self.data_dir = str(data_dir) if data_dir is not None else None
        self.responses: dict[tuple[str, ...], Any] = dict(responses or {})
        self.daemon_offline = False
        self.projects: dict[str, WorldProject] = {}
        self.sessions: dict[str, WorldSession] = {}
        self.reviews: dict[str, list[dict[str, Any]]] = {}
        self.prs: list[WorldPr] = []
        self.gh_failing: list[str] = []
        self.faults: list[WorldFault] = []
        self.send_outcomes: list[str] = []
        self.delivered_cids: list[str] = []
        self.telegram_failing = False
        # What Timbre did, for the trace. Nothing below changes how the world answers.
        self.calls: list[list[str]] = []
        self.sends: list[list[str]] = []
        self.telegrams: list[str] = []
        self.violations: list[str] = []
        if self.data_dir is not None:
            self._ensure_reports_db()

    # -- the runner Timbre calls -------------------------------------------------

    @property
    def notifier(self) -> FakeTelegram:
        return FakeTelegram(self)

    def __call__(self, cmd: list[str], timeout: float) -> Any:
        self.calls.append(list(cmd))
        key = tuple(cmd)
        if key in self.responses:
            return self.responses[key]
        exe, args = cmd[0], list(cmd[1:])
        fault = self._take_fault(args)
        if fault is not None:
            return fault
        if Path(exe).name.startswith("gh"):
            return self._gh(args)
        return self._ao(args)

    def _take_fault(self, args: list[str]) -> Any:
        for fault in self.faults:
            if fault.count > 0 and args[: len(fault.prefix)] == fault.prefix:
                fault.count -= 1
                return cmd_result(fault.returncode, fault.stdout, fault.stderr)
        return None

    def _ao(self, args: list[str]) -> Any:
        if args and args[0] in FORBIDDEN_SUBCOMMANDS:
            self.violations.append(f"forbidden subcommand: {args[0]}")
            return cmd_result(1, "", f"forbidden: {args[0]}")
        if args == ["--version"]:
            return cmd_result(0, f"ao version {self.ao_version}\n")
        if args == ["status", "--json"]:
            if self.daemon_offline:
                return cmd_result(1, "", "connection refused: daemon is not running")
            status: dict[str, Any] = {"state": "ready"}
            if self.data_dir is not None:
                status["dataDir"] = self.data_dir
            return _ok(status)
        if args == ["project", "ls", "--json"]:
            return _ok({"projects": [{"id": pid} for pid in self.projects]})
        if len(args) == 4 and args[:2] == ["project", "get"] and args[3] == "--json":
            return self._project_get(args[2])
        if len(args) >= 3 and args[:2] == ["project", "set-config"]:
            return self._project_set_config(args[2], args[3:])
        if args == ["session", "ls", "-a", "--include-terminated", "--json"]:
            return _ok({"data": [self._session_item(s) for s in self.sessions.values()]})
        if len(args) == 8 and args[:2] == ["session", "get"] and args[3] == "--transcript":
            return self._session_get(args[2], int(args[4]))
        if len(args) == 4 and args[:2] == ["review", "ls"] and args[3] == "--json":
            return _ok({"reviews": self.reviews.get(args[2], [])})
        if args and args[0] == "send":
            return self._send(args)
        self.violations.append(f"unexpected command: {' '.join(args[:3])}")
        return cmd_result(1, "", f"unexpected command: {args!r}")

    def _gh(self, args: list[str]) -> Any:
        if args[:2] != ["pr", "list"] or "--repo" not in args:
            self.violations.append(f"unexpected gh command: {' '.join(args[:3])}")
            return cmd_result(1, "", "unexpected gh command")
        repo = args[args.index("--repo") + 1]
        if repo.lower() in (r.lower() for r in self.gh_failing):
            return cmd_result(1, "", "HTTP 502: Bad Gateway (https://api.github.com/graphql)")
        # gh lists newest first and stops at --limit, 30 when the flag is absent.
        limit = int(_flag(args, "--limit") or GH_DEFAULT_LIMIT)
        open_prs = [pr for pr in self.prs if pr.repo.lower() == repo.lower()]
        return _ok([self._pr_item(pr) for pr in reversed(open_prs)][:limit])

    # -- AO payloads -------------------------------------------------------------

    def _project_get(self, project_id: str) -> Any:
        project = self.projects.get(project_id)
        if project is None:
            return cmd_result(1, "", f"project not found: {project_id}")
        config: dict[str, Any] = {
            "worker": {"agentConfig": {"model": project.worker_model} if project.worker_model else {}},
            "orchestrator": {
                "agentConfig": (
                    {"model": project.orchestrator_model} if project.orchestrator_model else {}
                )
            },
        }
        if project.orchestrator_rules is not None:
            config["orchestratorRules"] = project.orchestrator_rules
        if project.agent_rules is not None:
            config["agentRules"] = project.agent_rules
        return _ok({"status": "ok", "project": {"id": project.id, "repo": project.repo, "config": config}})

    def _project_set_config(self, project_id: str, flags: list[str]) -> Any:
        project = self.projects.get(project_id)
        if project is None:
            return cmd_result(1, "", f"project not found: {project_id}")
        idx = 0
        while idx < len(flags):
            flag = flags[idx]
            if flag == "--orchestrator-rules":
                project.orchestrator_rules = flags[idx + 1]
                idx += 2
            elif flag == "--agent-rules":
                project.agent_rules = flags[idx + 1]
                idx += 2
            elif flag == "--json":
                idx += 1
            else:
                return cmd_result(1, "", f"unknown flag: {flag}")
        return _ok({"status": "ok", "project": {"id": project_id}})

    def _session_item(self, session: WorldSession) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": session.id,
            "projectId": session.project_id,
            "role": session.role,
            "status": session.status,
            "activity": session.activity,
            "isTerminated": session.is_terminated,
            "lastActivityAt": session.last_activity_at,
            "updatedAt": session.updated_at,
            "prs": [{"number": n} for n in session.prs],
        }
        for name, value in session.raw_overrides.items():
            if value is None:
                item.pop(name, None)
            else:
                item[name] = value
        return item

    def _session_get(self, session_id: str, window: int) -> Any:
        session = self.sessions.get(session_id)
        if session is None:
            return cmd_result(1, "", f"session not found: {session_id}")
        narrow = window <= NARROW_WINDOW
        shown_turns = session.turns[-(TURNS_SHOWN_NARROW if narrow else TURNS_SHOWN_WIDE) :]
        shown_ids = {turn["id"] for turn in shown_turns}
        limit = ENTRIES_PER_TURN_SHOWN * (len(shown_turns) or 1)
        entries = [e for e in session.entries if e.get("turnId") in shown_ids][-limit:]
        transcript: dict[str, Any] = {
            "entries": entries,
            "hasMoreBefore": len(entries) < len(session.entries),
        }
        if not (narrow and session.turns_need_wide_window):
            transcript["turns"] = shown_turns
        return _ok({"session": {"id": session.id, "projectId": session.project_id}, "transcript": transcript})

    @staticmethod
    def _pr_item(pr: WorldPr) -> dict[str, Any]:
        if pr.ci == "none":
            rollup: list[dict[str, Any]] = []
        elif pr.ci == "pending":
            rollup = [{"__typename": "CheckRun", "name": "ci", "status": "in_progress", "conclusion": ""}]
        else:
            rollup = [
                {
                    "__typename": "CheckRun",
                    "name": "ci",
                    "status": "completed",
                    "conclusion": "success" if pr.ci == "passing" else "failure",
                }
            ]
        return {
            "number": pr.number,
            "state": "OPEN",
            "headRefOid": pr.head_sha,
            "updatedAt": pr.updated_at,
            "statusCheckRollup": rollup,
        }

    # -- ao send -----------------------------------------------------------------

    def _send(self, args: list[str]) -> Any:
        self.sends.append(["ao", *args])
        session_id = _flag(args, "--session")
        cid = _flag(args, "--client-message-id")
        target = self.sessions.get(session_id or "")
        if target is None or target.role != "orchestrator" or target.is_terminated:
            self.violations.append(f"send to a session that is not a live orchestrator: {session_id}")
        if "--steer" not in args:
            self.violations.append("send without --steer")
        if "--recover-only" in args:
            if cid in self.delivered_cids:
                return cmd_result(0, "recovered\n")
            return cmd_result(1, "", "client-message-id not found")
        outcome = self.send_outcomes.pop(0) if self.send_outcomes else SEND_OK
        if outcome in (SEND_OK, SEND_LOST) and cid is not None and cid not in self.delivered_cids:
            self.delivered_cids.append(cid)
        if outcome == SEND_OK:
            return cmd_result(0, "ok\n")
        return cmd_result(1, "", "ao send: transport error")

    # -- ao.db -------------------------------------------------------------------

    def _ensure_reports_db(self) -> None:
        assert self.data_dir is not None
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(Path(self.data_dir) / "ao.db")
        try:
            conn.execute(REPORTS_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def add_report(
        self,
        *,
        report_id: str,
        session_id: str,
        project_id: str,
        state: str,
        created_at: str,
        delivery_state: str = "pending",
    ) -> None:
        """Store a report the way AO does, in the sqlite file `ao status` points to."""
        if self.data_dir is None:
            raise ValueError("this world has no data_dir, so it has no ao.db")
        stamp = ao_report_timestamp(created_at)
        conn = sqlite3.connect(Path(self.data_dir) / "ao.db")
        try:
            conn.execute(
                "INSERT INTO reports (id, session_id, project_id, state, note,"
                " created_at, available_at, delivery_state) VALUES (?,?,?,?,?,?,?,?)",
                (report_id, session_id, project_id, state, "<redactado>", stamp, stamp, delivery_state),
            )
            conn.commit()
        finally:
            conn.close()

    # -- persistence between processes -------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "ao_version": self.ao_version,
            "data_dir": self.data_dir,
            "daemon_offline": self.daemon_offline,
            "projects": [asdict(p) for p in self.projects.values()],
            "sessions": [asdict(s) for s in self.sessions.values()],
            "reviews": self.reviews,
            "prs": [asdict(pr) for pr in self.prs],
            "gh_failing": list(self.gh_failing),
            "faults": [asdict(f) for f in self.faults],
            "send_outcomes": list(self.send_outcomes),
            "delivered_cids": list(self.delivered_cids),
            "telegram_failing": self.telegram_failing,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AoWorld:
        world = cls(data_dir=None, ao_version=data["ao_version"])
        world.data_dir = data["data_dir"]
        world.daemon_offline = data["daemon_offline"]
        world.projects = {p["id"]: WorldProject(**p) for p in data["projects"]}
        world.sessions = {s["id"]: WorldSession(**s) for s in data["sessions"]}
        world.reviews = {k: list(v) for k, v in data["reviews"].items()}
        world.prs = [WorldPr(**pr) for pr in data["prs"]]
        world.gh_failing = list(data["gh_failing"])
        world.faults = [WorldFault(**f) for f in data["faults"]]
        world.send_outcomes = list(data["send_outcomes"])
        world.delivered_cids = list(data["delivered_cids"])
        world.telegram_failing = data["telegram_failing"]
        return world

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_dict(), indent=1), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> AoWorld:
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))


def _flag(args: list[str], name: str) -> str | None:
    if name in args:
        idx = args.index(name)
        if idx + 1 < len(args):
            return args[idx + 1]
    return None
