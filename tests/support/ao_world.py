"""One double for everything Timbre talks to: AO's CLI, `gh`, `ao.db` and Telegram.

`AoWorld` answers the argv Timbre builds, the way AO 0.15.x and `gh` answer it, from
a small model of projects, sessions, turns, PRs and reviews. Everything it holds is
plain JSON data, so a world can be written to disk after a tick and picked up by
another process running another tree (that is how `tools/replay_diff.py` cuts a
scenario between the base and the head).

The same class also takes the descriptions the older doubles used, so no test keeps a
second AO double:

- `responses`: exact argv -> answer, checked first (the old `FakeRunner`).
- `projects` / `sessions` / `turns_by_session` / `transcripts_by_session` /
  `prs_by_repo` / `gh_errors_by_repo` / `on_send` / `send_returncode`: the in-memory
  session world (the old `FakeAoWorld`).
- `project_id` with `orchestrator_rules` / `agent_rules` / `status_result` /
  `get_result` / `set_result` / `session_ls_result` / `send_result`: the stateful
  rules runner (the old `FakeProjectRunner`).
- `faults` as a prefix -> answer map, `transcripts` and `transcript_default`: the
  fault-injecting world of `test_tick_isolation` (the old `World`).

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
LEGACY_AO_VERSION = "0.14.0"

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

FAKE_PROJECT_ID = "prueba-sandbox"
FAKE_RULES_STATUS = {"state": "ready", "pid": 1234, "port": 3001, "health": "ok"}
FAKE_RULES_VERSION = "ao version 0.15.3 commit dec37bc9941e built 2026-11-16T15:58:11Z\n"
LEGACY_SESSION_LS = ["session", "ls", "-a", "--include-terminated", "--json"]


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


class Call(tuple):
    """One argv Timbre sent. Compares equal to the same argv as a list or a tuple."""

    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        if isinstance(other, list):
            return tuple(self) == tuple(other)
        return tuple.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    __hash__ = tuple.__hash__


@dataclass
class WorldProject:
    id: str
    repo: str | None = None  # the URL AO stores, e.g. https://github.com/owner/repo-1
    worker_model: str | None = None
    orchestrator_model: str | None = None
    orchestrator_rules: str | None = None
    agent_rules: str | None = None
    config: dict[str, Any] | None = None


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

    def __init__(self, world: AoWorld | None = None, *, ok: bool = True, detail: str = "sent") -> None:
        self.world = world
        self.ok = ok
        self.detail = detail
        self.messages: list[str] = world.telegrams if world is not None else []

    @property
    def texts(self) -> list[str]:
        return self.messages

    def __call__(self, text: str) -> Any:
        self.messages.append(text)
        if self.world is not None:
            if self.world.telegram_failing:
                return _timbre().NotifyResult(ok=False, detail="telegram no responde")
            return _timbre().NotifyResult(ok=True, detail="sent")
        return _timbre().NotifyResult(ok=self.ok, detail=self.detail)


class AoWorld:
    """In-memory AO + gh + ao.db, answering Timbre's argv as the real tools do."""

    def __init__(
        self,
        responses: dict[tuple[str, ...], Any] | None = None,
        *,
        data_dir: Path | str | None = None,
        ao_version: str | None = None,
        daemon_offline: bool = False,
        projects: list[Any] | tuple[Any, ...] | dict[str, WorldProject] | None = None,
        sessions: list[Any] | dict[str, WorldSession] | None = None,
        reviews_by_session: dict[str, list[dict[str, Any]]] | None = None,
        prs_by_repo: dict[str, list[dict[str, Any]]] | None = None,
        gh_errors_by_repo: dict[str, Any] | None = None,
        send_returncode: int = 0,
        send_stderr: str = "",
        on_send: Any = None,
        turns_by_session: dict[str, list[dict[str, Any]]] | None = None,
        transcripts_by_session: dict[str, Any] | None = None,
        transcripts: dict[str, Any] | None = None,
        transcript_default: Any = None,
        faults: list[WorldFault] | dict[tuple[str, ...], Any] | None = None,
        contract_error_on: str | None = None,
        project_id: str | None = None,
        orchestrator_rules: str | None = None,
        agent_rules: str | None = None,
        status_result: Any = None,
        get_result: Any = None,
        set_result: Any = None,
        session_ls_result: Any = None,
        send_result: Any = None,
    ) -> None:
        self.ao_version = ao_version
        self.data_dir = str(data_dir) if data_dir is not None else None
        self.responses: dict[tuple[str, ...], Any] = dict(responses or {})
        self.daemon_offline = daemon_offline
        self.projects: dict[str, WorldProject] = {}
        self.sessions: dict[str, WorldSession] = {}
        self.reviews: dict[str, list[dict[str, Any]]] = {}
        self.prs: list[WorldPr] = []
        self.gh_failing: list[str] = []
        self.faults: list[WorldFault] | dict[tuple[str, ...], Any] = faults if faults is not None else []
        self.send_outcomes: list[str] = []
        self.delivered_cids: list[str] = []
        self.telegram_failing = False
        # What Timbre did, for the trace. Nothing below changes how the world answers.
        self.calls: list[Call] = []
        self.sends: list[list[str]] = []
        self.telegrams: list[str] = []
        self.violations: list[str] = []
        # The descriptions the older doubles took, kept as a profile.
        self.contract_error_on = contract_error_on
        self.on_send = on_send
        self.send_returncode = send_returncode
        self.send_stderr = send_stderr
        self.reviews_by_session = reviews_by_session or {}
        self.prs_by_repo = prs_by_repo or {}
        self.gh_errors_by_repo = gh_errors_by_repo or {}
        self.turns_by_session = turns_by_session or {}
        self.transcripts_by_session = transcripts_by_session or {}
        self.transcripts = transcripts
        self.transcript_default = transcript_default
        self.project_id = project_id or FAKE_PROJECT_ID
        self.orchestrator_rules = orchestrator_rules
        self.agent_rules = agent_rules
        self.status_result = status_result
        self.get_result = get_result
        self.set_result = set_result
        self.session_ls_result = session_ls_result
        self.send_result = send_result
        self._profile = self._pick_profile(sessions, projects, responses)
        if self.ao_version is None:
            self.ao_version = LEGACY_AO_VERSION if self._profile == "legacy" else AO_VERSION
        if self._profile == "rules":
            self.sessions = sessions if isinstance(sessions, list) else []
        elif self._profile == "legacy":
            self.projects = self._legacy_projects(projects)
            self.sessions = sessions if isinstance(sessions, list) else []
        elif self._profile == "canonical":
            self._load_canonical(projects, sessions)
        if self.data_dir is not None:
            self._ensure_reports_db()

    def _pick_profile(self, sessions: Any, projects: Any, responses: Any) -> str:
        if isinstance(sessions, dict) or isinstance(projects, dict):
            return "canonical"
        rules = (
            self.project_id != FAKE_PROJECT_ID
            or self.orchestrator_rules is not None
            or self.agent_rules is not None
            or self.status_result is not None
            or self.get_result is not None
            or self.set_result is not None
            or self.session_ls_result is not None
            or self.send_result is not None
        )
        if rules:
            return "rules"
        legacy = (
            sessions is not None
            or projects is not None
            or self.daemon_offline
            or self.contract_error_on is not None
            or self.on_send is not None
            or bool(self.reviews_by_session)
            or bool(self.prs_by_repo)
            or bool(self.gh_errors_by_repo)
            or bool(self.turns_by_session)
            or bool(self.transcripts_by_session)
            or self.transcripts is not None
            or self.transcript_default is not None
            or isinstance(self.faults, dict)
            or self.send_returncode != 0
            or self.send_stderr != ""
        )
        if legacy:
            return "legacy"
        if responses is not None:
            return "runner"
        return "canonical"

    def _load_canonical(self, projects: Any, sessions: Any) -> None:
        self.projects = dict(projects or {})
        self.sessions = dict(sessions or {})

    @staticmethod
    def _legacy_projects(projects: Any) -> list[dict[str, Any]]:
        if projects is None:
            return [{"id": "proj-a", "repo": None}]
        out: list[dict[str, Any]] = []
        for project in projects:
            if isinstance(project, str):
                out.append({"id": project, "repo": None})
            elif isinstance(project, WorldProject):
                out.append({"id": project.id, "repo": project.repo, "config": project.config})
            else:
                out.append(dict(project))
        return out

    @property
    def _rules(self) -> bool:
        return self._profile == "rules"

    @property
    def _legacy(self) -> bool:
        return self._profile == "legacy"

    # -- the runner Timbre calls -------------------------------------------------

    @property
    def notifier(self) -> FakeTelegram:
        return FakeTelegram(self)

    @property
    def send_calls(self) -> list[list[str]]:
        return self.sends

    @property
    def all_calls(self) -> list[list[str]]:
        return [list(call) for call in self.calls]

    def fail(self, *prefix: str, rc: int = 1, stderr: str = "") -> None:
        """Answer `rc/stderr` to every call whose argv starts with `prefix`."""
        if not isinstance(self.faults, dict):
            self.faults = {}
        self.faults[tuple(prefix)] = cmd_result(rc, "", stderr)

    def __call__(self, cmd: list[str], timeout: float) -> Any:
        self.calls.append(Call(cmd))
        key = tuple(cmd)
        if key in self.responses:
            return self.responses[key]
        args = list(cmd[1:])
        if self._profile == "runner":
            synthesized = self._synthesized_session_get(cmd)
            if synthesized is not None:
                return synthesized
            raise AssertionError(f"Unexpected command invoked: {cmd!r}")
        fault = self._take_fault(args)
        if fault is not None:
            return fault
        if self._rules:
            return self._rules_ao(args)
        exe = cmd[0]
        if Path(exe).name.startswith("gh"):
            return self._gh(args)
        return self._legacy_ao(args) if self._legacy else self._ao(args)

    def _take_fault(self, args: list[str]) -> Any:
        if isinstance(self.faults, dict):
            for prefix, result in self.faults.items():
                if tuple(args[: len(prefix)]) == tuple(prefix):
                    return result
            return None
        for fault in self.faults:
            if fault.count > 0 and args[: len(fault.prefix)] == fault.prefix:
                fault.count -= 1
                return cmd_result(fault.returncode, fault.stdout, fault.stderr)
        return None

    def _synthesized_session_get(self, cmd: list[str]) -> Any:
        """The old `FakeRunner`: a `session get` built from a `session ls` answer."""
        if not (len(cmd) == 9 and cmd[1] == "session" and cmd[2] == "get" and cmd[4] == "--transcript"):
            return None
        session_id = cmd[3]
        for key, response in self.responses.items():
            if not (len(key) == 6 and key[1:5] == ("session", "ls", "-a", "--include-terminated")):
                continue
            try:
                payload = json.loads(response.stdout.lstrip("\ufeff"))
            except (json.JSONDecodeError, AttributeError):
                continue
            for session in payload.get("data") or []:
                if session.get("id") != session_id:
                    continue
                last_at = session.get("lastActivityAt")
                activity = session.get("activity")
                state = "running" if activity == "active" else "completed"
                turn: dict[str, object] = {
                    "id": f"turn-{session_id}-{last_at}",
                    "state": state,
                    "requestedAt": last_at,
                }
                if state == "completed":
                    turn["completedAt"] = last_at
                return _ok({"transcript": {"turns": [turn]}})
        return None

    # -- canonical AO ------------------------------------------------------------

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
        if args == LEGACY_SESSION_LS:
            return _ok({"data": [self._session_item(s) for s in self.sessions.values()]})
        if len(args) == 8 and args[:2] == ["session", "get"] and args[3] == "--transcript":
            return self._session_get(args[2], int(args[4]))
        if len(args) == 4 and args[:2] == ["review", "ls"] and args[3] == "--json":
            return _ok({"reviews": self.reviews.get(args[2], [])})
        if args and args[0] == "send":
            return self._send(args)
        self.violations.append(f"unexpected command: {' '.join(args[:3])}")
        return cmd_result(1, "", f"unexpected command: {args!r}")

    # -- legacy AO world ---------------------------------------------------------

    def _legacy_ao(self, args: list[str]) -> Any:
        if args == ["--version"]:
            return cmd_result(0, f"ao version {self.ao_version}\n")
        if args == ["status", "--json"]:
            if self.daemon_offline:
                return cmd_result(1, "", "connection refused: daemon is not running")
            if self.contract_error_on == "status":
                return cmd_result(0, "{not valid json")
            status: dict[str, Any] = {"state": "ready"}
            if self.data_dir is not None:
                status["dataDir"] = self.data_dir
            return _ok(status)
        if args == ["project", "ls", "--json"]:
            if self.contract_error_on == "project_ls":
                return _ok({"unexpected": []})
            return _ok({"projects": [{"id": p["id"]} for p in self.projects]})
        if len(args) >= 3 and args[0] == "project" and args[1] == "get":
            return self._legacy_project_get(args[2])
        if args == LEGACY_SESSION_LS:
            if self.contract_error_on == "session_ls":
                return _ok({"wrong_key": []})
            return _ok({"data": self.sessions})
        if len(args) == 8 and args[0] == "session" and args[1] == "get":
            return self._legacy_session_get(args[2])
        if len(args) >= 3 and args[0] == "review" and args[1] == "ls":
            return _ok({"reviews": self.reviews_by_session.get(args[2], [])})
        if args and args[0] == "send":
            return self._legacy_send(args)
        return cmd_result(1, "", f"unexpected command: {args}")

    def _legacy_project_get(self, project_id: str) -> Any:
        for project in self.projects:
            if project["id"] != project_id:
                continue
            payload: dict[str, Any] = {"id": project_id, "repo": project.get("repo")}
            if "config" in project and project["config"] is not None:
                payload["config"] = project["config"]
            return _ok({"project": payload})
        return cmd_result(1, "", f"project not found: {project_id}")

    def _legacy_session_get(self, session_id: str) -> Any:
        if self.transcripts is not None:
            raw = self.transcripts.get(session_id, self.transcript_default)
            if isinstance(raw, str):
                return cmd_result(0, raw)
            if raw is not None:
                return _ok(raw)
        if session_id in self.transcripts_by_session:
            return _ok(self.transcripts_by_session[session_id])
        if session_id in self.turns_by_session:
            return _ok({"transcript": {"turns": self.turns_by_session[session_id]}})
        for session in self.sessions:
            if session.get("id") != session_id:
                continue
            last_at = session.get("lastActivityAt")
            state = "running" if session.get("activity") == "active" else "completed"
            turn: dict[str, Any] = {
                "id": f"turn-{session_id}-{last_at}",
                "state": state,
                "requestedAt": last_at,
            }
            if state == "completed":
                turn["completedAt"] = last_at
            return _ok({"transcript": {"turns": [turn]}})
        return cmd_result(1, "", "this session has no durable transcript")

    def _legacy_send(self, args: list[str]) -> Any:
        self.sends.append(["ao", *args])
        if self.on_send is not None:
            override = self.on_send(["ao", *args])
            if override is not None:
                return override
        if self.send_returncode != 0:
            return cmd_result(self.send_returncode, "", self.send_stderr)
        return cmd_result(0, "ok\n")

    # -- the stateful rules runner ----------------------------------------------

    def _rules_ao(self, args: list[str]) -> Any:
        if args == ["status", "--json"]:
            return self.status_result if self.status_result is not None else _ok(FAKE_RULES_STATUS)
        if args == ["--version"]:
            return cmd_result(0, FAKE_RULES_VERSION)
        if args == ["project", "get", self.project_id, "--json"]:
            if self.get_result is not None:
                return self.get_result
            config: dict[str, Any] = {
                "worker": {"agent": "opencode-v2"},
                "orchestrator": {"agentConfig": {}},
            }
            if self.orchestrator_rules is not None:
                config["orchestratorRules"] = self.orchestrator_rules
            if self.agent_rules is not None:
                config["agentRules"] = self.agent_rules
            return _ok({"status": "ok", "project": {"id": self.project_id, "name": "Sandbox", "config": config}})
        if len(args) >= 4 and args[:3] == ["project", "set-config", self.project_id]:
            if self.set_result is not None:
                return self.set_result
            self._rules_set_config(args[3:])
            return _ok({"status": "ok", "project": {"id": self.project_id}})
        if args == LEGACY_SESSION_LS:
            if self.session_ls_result is not None:
                return self.session_ls_result
            return _ok({"data": self.sessions})
        if args and args[0] == "send":
            self.sends.append(["ao", *args])
            if self.send_result is not None:
                return self.send_result
            return cmd_result(0, "ok\n")
        raise AssertionError(f"Unexpected command invoked: {' '.join(args)!r}")

    def _rules_set_config(self, flags: list[str]) -> None:
        idx = 0
        while idx < len(flags):
            flag = flags[idx]
            if flag == "--orchestrator-rules":
                self.orchestrator_rules = flags[idx + 1]
                idx += 2
            elif flag == "--agent-rules":
                self.agent_rules = flags[idx + 1]
                idx += 2
            elif flag == "--json":
                idx += 1
            else:
                raise AssertionError(f"Unexpected set-config flag: {flag!r}")

    # -- AO payloads -------------------------------------------------------------

    def _project_get(self, project_id: str) -> Any:
        project = self.projects.get(project_id)
        if project is None:
            return cmd_result(1, "", f"project not found: {project_id}")
        config: dict[str, Any] = project.config or {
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

    # -- gh ----------------------------------------------------------------------

    def _gh(self, args: list[str]) -> Any:
        if args[:2] != ["pr", "list"] or "--repo" not in args:
            self.violations.append(f"unexpected gh command: {' '.join(args[:3])}")
            return cmd_result(1, "", "unexpected gh command")
        repo = args[args.index("--repo") + 1]
        if self._legacy:
            if repo in self.gh_errors_by_repo:
                return self.gh_errors_by_repo[repo]
            return cmd_result(0, json.dumps(self.prs_by_repo.get(repo, [])))
        if repo.lower() in (r.lower() for r in self.gh_failing):
            return cmd_result(1, "", "HTTP 502: Bad Gateway (https://api.github.com/graphql)")
        # gh lists newest first and stops at --limit, 30 when the flag is absent.
        limit = int(_flag(args, "--limit") or GH_DEFAULT_LIMIT)
        open_prs = [pr for pr in self.prs if pr.repo.lower() == repo.lower()]
        return _ok([self._pr_item(pr) for pr in reversed(open_prs)][:limit])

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
        except sqlite3.DatabaseError:
            # A deliberately broken file (the unreadable-reports cases) is left as is:
            # Timbre reads it later and reports the gap.
            pass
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
