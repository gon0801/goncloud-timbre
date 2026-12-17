"""Clients for Agent Orchestrator and GitHub's `gh`, and one table for AO's failures.

Every AO command Timbre runs goes through `AoClient`: run it through the guard,
classify a failure with `classify`, decode the JSON. Callers name a command by its
template (`ao project get <project> --json`): the template never carries ids, the
argv and the rendered command do. `GhClient` is the same shape for `gh pr list`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
import json
import re
from typing import Any

from timbre.guard import (
    CmdResult,
    CommandRunner,
    GH_PR_LIST_LIMIT,
    LockViolationError,
    gh_pr_list_argv,
    run_guarded,
)
from timbre.models import CliContractError, DaemonOffline

# The two timeouts the tick uses for AO: sending a notice and reading an object.
# Windows hosts under heavy CPU load (e.g. Blender renders) with hundreds of terminated
# sessions routinely push `ao.exe` past 10s; 25s gives each call room while OsLock skips
# overlapping ticks safely if a slow tick runs past 60s.
AO_SEND_TIMEOUT_SECONDS = 25.0
AO_READ_TIMEOUT_SECONDS = 25.0


# A model id names its provider before the slash: `deepseek/deepseek-flash` bills to
# DeepSeek. Only the providers seen on these machines get a display name; anything
# else stays unnamed rather than guessed.
_MODEL_PROVIDERS: dict[str, str] = {
    "opencode": "OpenCode",
    "deepseek": "DeepSeek",
}


# Command templates. A global command's template is the command itself.
STATUS_CMD = "ao status --json"
PROJECT_LS_CMD = "ao project ls --json"
PROJECT_GET_CMD = "ao project get <project> --json"
SESSION_LS_CMD = "ao session ls -a --include-terminated --json"
REVIEW_LS_CMD = "ao review ls <session> --json"
SET_CONFIG_CMD = "ao project set-config <project> --json"


class AoFault(str, Enum):
    OFFLINE = "offline"  # daemon or binary unreachable: the tick stops, nothing is marked
    TRANSIENT = "transient"  # timeout, interrupt, busy, 429/5xx: the next tick tries again
    MISSING = "missing"  # the object vanished between the listing and the read
    REJECTED = "rejected"  # 401/403/permission: nothing is marked lost
    CONTRACT = "contract"  # AO answered in a shape Timbre does not know


# 124 = the guard's timeout; 3221225786 / -1073741510 = Windows STATUS_CONTROL_C_EXIT.
TRANSIENT_RETURNCODES: frozenset[int] = frozenset({124, 3221225786, -1073741510})
# 126 = the binary could not be executed; 127 = the binary was not found.
OFFLINE_RETURNCODES: frozenset[int] = frozenset({126, 127})
OFFLINE_MARKERS: tuple[str, ...] = (
    "connection refused",
    "daemon is not running",
    "daemon not running",
    "no such file or directory",
    "connectex",
    "cannot connect",
    "not reachable",
    "unreachable",
)
MISSING_MARKERS: tuple[str, ...] = ("not found",)
_REJECTED_RE = re.compile(r"\b(?:401|403)\b|unauthorized|forbidden|permission denied")
# A status code counts only next to the word that introduces it: a bare 5xx could be
# part of an id (`proj-512`) inside an answer that is really a broken contract.
_TRANSIENT_RE = re.compile(
    r"\b(?:http(?:/[\d.]+)?|status|code)\W{0,3}(?:429|5\d\d)\b|too many requests|database is locked"
)
# The third TRANSIENT read of one item in the same tick stops the tick as offline: with
# the daemon hung, reading on would add a timeout per session; stopping at the first
# would bring back B1 for one slow session. The uncapped re-read does not count.
TRANSIENT_ITEM_LIMIT = 3
_SEMVER_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][\w.-]+)?)\b")
_PLACEHOLDER_RE = re.compile(r"^<[a-z_]+>$")


def classify(result: CmdResult, *, item_scoped: bool) -> AoFault | None:
    """The one table of AO failures. `None` means the command succeeded.

    Return codes decide first: 124 and STATUS_CONTROL_C_EXIT are TRANSIENT, 126 and
    127 OFFLINE. Then the text: a daemon that cannot be reached is OFFLINE, "not
    found" on a read of one object is MISSING, 401/403/permission is REJECTED,
    429/5xx/"database is locked" is TRANSIENT. Anything else is CONTRACT.
    """
    if result.returncode == 0:
        return None
    if result.returncode in TRANSIENT_RETURNCODES:
        return AoFault.TRANSIENT
    if result.returncode in OFFLINE_RETURNCODES:
        return AoFault.OFFLINE
    text = output_text(result)
    if any(marker in text for marker in OFFLINE_MARKERS):
        return AoFault.OFFLINE
    if item_scoped and any(marker in text for marker in MISSING_MARKERS):
        return AoFault.MISSING
    if _REJECTED_RE.search(text):
        return AoFault.REJECTED
    if _TRANSIENT_RE.search(text):
        return AoFault.TRANSIENT
    return AoFault.CONTRACT


def output_text(result: CmdResult) -> str:
    return f"{result.stderr}\n{result.stdout}".lower()


def cmd_detail(result: CmdResult) -> str:
    """The first line a failed command printed, or its exit code."""
    detail = result.stderr.strip() or result.stdout.strip()
    if detail:
        return detail.splitlines()[0]
    return f"exit code {result.returncode}"


_CID_NOT_FOUND_MARKERS: tuple[str, ...] = (
    "unknown client-message-id",
    "unknown client_message_id",
    "client-message-id not found",
    "client_message_id not found",
    "message not found",
    "no pending message",
)


def is_cid_not_found(result: CmdResult) -> bool:
    """AO refused a `--recover-only` because it holds no message under that id.

    Only a "not found" that names the client message id counts: `session not found`
    is a different answer and must fall through to a new send.
    """
    combined = output_text(result)
    if any(marker in combined for marker in _CID_NOT_FOUND_MARKERS):
        return True
    has_cid_mention = (
        "client-message-id" in combined
        or "client_message_id" in combined
        or "client message id" in combined
    )
    return has_cid_mention and "not found" in combined


def parse_json(raw: str) -> tuple[Any, str | None]:
    try:
        return json.loads(raw.lstrip("\ufeff")), None
    except json.JSONDecodeError as exc:
        return None, f"malformed JSON: {exc}"


def render(template: str, args: Sequence[str]) -> list[str]:
    """Fill each `<placeholder>` token of `template`, in order, with `args`."""
    tokens = template.split()
    slots = [i for i, token in enumerate(tokens) if _PLACEHOLDER_RE.match(token)]
    if len(slots) != len(args):
        raise ValueError(f"template {template!r} takes {len(slots)} values, got {len(args)}")
    for slot, value in zip(slots, args):
        tokens[slot] = value
    return tokens


def is_global(template: str) -> bool:
    """A global command names no object: `ao status --json`, `ao project ls --json`."""
    return not any(_PLACEHOLDER_RE.match(token) for token in template.split())


def _subcommand(template: str) -> str:
    """`ao project get <project> --json` -> `project get`."""
    words: list[str] = []
    for token in template.split()[1:]:
        if token.startswith("-") or _PLACEHOLDER_RE.match(token):
            break
        words.append(token)
    return " ".join(words)


@dataclass(frozen=True, slots=True)
class AoError:
    fault: AoFault
    command: str  # template, never the argv with ids
    detail: str
    rendered: str  # the command with its ids, as alerts have always named it
    output: str = field(default="", repr=False, compare=False)  # lowercased stderr + stdout

    def mentions(self, markers: Sequence[str]) -> bool:
        return any(marker in self.output for marker in markers)


def as_stop(
    err: AoError,
    ao_version: Callable[[], str],
    *,
    project_id: str | None = None,
    session_id: str | None = None,
) -> DaemonOffline | CliContractError:
    """What a failed AO command stops the read with.

    OFFLINE and TRANSIENT stop it as `DaemonOffline`, and so does REJECTED on a
    global command (plan §6.1(2): nothing can be marked, as with AO down); the rest
    is a contract error. The AO version is asked only for a contract error.
    """
    if err.fault in (AoFault.OFFLINE, AoFault.TRANSIENT):
        return DaemonOffline(reason=err.detail)
    if err.fault is AoFault.REJECTED and is_global(err.command):
        return DaemonOffline(reason=err.detail)
    return CliContractError(
        ao_version=ao_version(),
        command=err.rendered,
        detail=err.detail,
        project_id=project_id,
        session_id=session_id,
    )


def read_ao_version(runner: CommandRunner | None, ao_bin: str, timeout: float) -> str:
    res = run_guarded(runner, [ao_bin, "--version"], timeout, scope="read")
    if res.returncode != 0:
        return "unknown"
    text = (res.stdout or res.stderr).strip()
    if not text:
        return "unknown"
    match = _SEMVER_RE.search(text)
    if match:
        return match.group(1)
    return text.splitlines()[0].strip()


class AoClient:
    """Runs AO commands through the guard and answers a value or an `AoError`.

    One client lives for one tick. It counts the item reads that came back
    TRANSIENT; from the `TRANSIENT_ITEM_LIMIT`-th on, such a read answers OFFLINE.
    """

    def __init__(self, runner: CommandRunner | None, ao_bin: str, timeout: float) -> None:
        self.runner = runner
        self.ao_bin = ao_bin
        self.timeout = timeout
        self._version: str | None = None
        self._transient_items = 0

    @property
    def version(self) -> str:
        if self._version is None:
            self._version = read_ao_version(self.runner, self.ao_bin, self.timeout)
        return self._version

    def read(
        self,
        template: str,
        args: Sequence[str] = (),
        *,
        item_scoped: bool = False,
        want_object: bool = False,
        counted: bool = True,
    ) -> Any | AoError:
        """Run a read and decode its JSON; `want_object` also rejects a non-object.

        `counted=False` keeps an optional re-read out of the TRANSIENT budget.
        """
        tokens = render(template, args)
        argv = [self.ao_bin, *tokens[1:]]
        res = run_guarded(self.runner, argv, self.timeout, scope="read")
        result = self._decode(template, " ".join(tokens), res, item_scoped=item_scoped,
                              want_object=want_object)
        if (
            isinstance(result, AoError)
            and result.fault is AoFault.TRANSIENT
            and item_scoped
            and counted
        ):
            self._transient_items += 1
            if self._transient_items >= TRANSIENT_ITEM_LIMIT:
                return replace(
                    result,
                    fault=AoFault.OFFLINE,
                    detail=f"{result.detail} ({TRANSIENT_ITEM_LIMIT} transient item reads this tick)",
                )
        return result

    def default_provider(self, project_id: str, role: str) -> str | None:
        """Name the account a role runs by default, as context for a bare balance error.

        A bare `402 - Insufficient Balance` names no provider, and a session can be
        spawned with a model of its own, so this is what the project is configured
        with, never a claim about which account is empty. A failed read leaves it
        unnamed, which is what the notice did before this lookup existed: the read is
        deliberate optimisation only on the happy path, so it never counts toward
        the tick's TRANSIENT budget and never stops the tick.
        """
        try:
            payload = self.read(
                PROJECT_GET_CMD,
                [project_id],
                item_scoped=True,
                want_object=True,
                counted=False,
            )
        except LockViolationError:
            # A name is worth nothing next to a tick that stops: drop the label instead.
            return None
        if isinstance(payload, AoError):
            return None
        project = payload.get("project")
        config = project.get("config") if isinstance(project, dict) else None
        section = config.get(role) if isinstance(config, dict) else None
        agent_config = section.get("agentConfig") if isinstance(section, dict) else None
        model = agent_config.get("model") if isinstance(agent_config, dict) else None
        if not isinstance(model, str) or "/" not in model:
            return None
        return _MODEL_PROVIDERS.get(model.split("/", 1)[0].strip().lower())

    def set_config(self, argv: list[str]) -> Any | AoError:
        """Run `ao project set-config <project> ... --json`, built and validated by `rules`."""
        rendered = " ".join(render(SET_CONFIG_CMD, [argv[3]]))
        res = run_guarded(self.runner, argv, self.timeout, scope="rules_sync")
        return self._decode(SET_CONFIG_CMD, rendered, res, item_scoped=False, want_object=True)

    def send(self, argv: list[str], *, timeout: float) -> CmdResult:
        """Run an `ao send` argv that `ActionGuard` built."""
        return run_guarded(self.runner, argv, timeout, scope="send")

    def shape_error(self, template: str, args: Sequence[str], detail: str) -> AoError:
        """A read that succeeded but answered in a shape Timbre does not know."""
        return AoError(AoFault.CONTRACT, template, detail, " ".join(render(template, args)))

    def stop(
        self,
        err: AoError,
        *,
        project_id: str | None = None,
        session_id: str | None = None,
    ) -> DaemonOffline | CliContractError:
        return as_stop(err, lambda: self.version, project_id=project_id, session_id=session_id)

    @staticmethod
    def _decode(
        template: str,
        rendered: str,
        res: CmdResult,
        *,
        item_scoped: bool,
        want_object: bool,
    ) -> Any | AoError:
        fault = classify(res, item_scoped=item_scoped)
        if fault is not None:
            return AoError(fault, template, cmd_detail(res), rendered, output_text(res))
        payload, json_err = parse_json(res.stdout)
        if json_err is not None:
            return AoError(AoFault.CONTRACT, template, json_err, rendered)
        if want_object and not isinstance(payload, dict):
            detail = f"{_subcommand(template)} payload is not a JSON object"
            return AoError(AoFault.CONTRACT, template, detail, rendered)
        return payload


def read_ready_status(client: AoClient) -> dict[str, Any] | DaemonOffline | CliContractError:
    """`ao status --json` once the daemon answers ready, or what stops the caller.

    The tick's read and `rules check`/`rules sync` ask this one place.
    """
    payload = client.read(STATUS_CMD, want_object=True)
    if isinstance(payload, AoError):
        return client.stop(payload)
    state = payload.get("state")
    if not isinstance(state, str) or not state:
        return client.stop(
            client.shape_error(STATUS_CMD, (), "missing or invalid required field 'state'")
        )
    if state != "ready":
        return DaemonOffline(reason=f"daemon state is {state!r}")
    return payload


class GhClient:
    """One client for `gh pr list`: run the allowlisted command, decode, or say why not."""

    def __init__(
        self,
        runner: CommandRunner | None,
        gh_bin: str,
        timeout: float,
    ) -> None:
        self.runner = runner
        self.gh_bin = gh_bin
        self.timeout = timeout

    def open_prs(self, repo: str) -> tuple[Any, str | None]:
        """The payload `gh` answered and `None`, or no payload and the reason it is unread."""
        res = run_guarded(
            self.runner,
            gh_pr_list_argv(self.gh_bin, repo),
            self.timeout,
            scope="read",
        )
        if res.returncode != 0:
            return None, f"gh pr list failed for {repo}: {cmd_detail(res)}"
        payload, json_err = parse_json(res.stdout)
        if json_err is not None:
            return None, f"gh pr list invalid JSON for {repo}: {json_err}"
        if isinstance(payload, list) and len(payload) >= GH_PR_LIST_LIMIT:
            # A full page may hide open PRs: reading it as complete would make the
            # missing ones look closed. Keep the repo's previous PRs instead (B7).
            return (
                None,
                f"gh pr list returned the limit of {GH_PR_LIST_LIMIT} PRs for {repo}; "
                "treated as unread",
            )
        return payload, None
