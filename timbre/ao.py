"""One client for Agent Orchestrator's CLI and one table that classifies its failures.

Every AO command Timbre runs goes through `AoClient`: run it through the guard,
classify a failure with `classify`, decode the JSON. Callers name a command by its
template (`ao project get <project> --json`): the template never carries ids, the
argv and the rendered command do.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
import json
import re
from typing import Any

from timbre.guard import CmdResult, CommandRunner, run_guarded
from timbre.models import CliContractError, DaemonOffline


# Command templates. A global command's template is the command itself.
STATUS_CMD = "ao status --json"
PROJECT_LS_CMD = "ao project ls --json"
PROJECT_GET_CMD = "ao project get <project> --json"
SESSION_LS_CMD = "ao session ls -a --include-terminated --json"
REVIEW_LS_CMD = "ao review ls <session> --json"
SET_CONFIG_CMD = "ao project set-config <project> --json"


class AoFault(str, Enum):
    OFFLINE = "offline"  # daemon or binary unreachable: the tick stops, nothing is marked
    TRANSIENT = "transient"  # timeout or interrupt: the next tick tries again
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
_SEMVER_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][\w.-]+)?)\b")
_PLACEHOLDER_RE = re.compile(r"^<[a-z_]+>$")


def classify(result: CmdResult, *, item_scoped: bool) -> AoFault | None:
    """The one table of AO failures. `None` means the command succeeded.

    Return codes decide first: 124 and STATUS_CONTROL_C_EXIT are TRANSIENT, 126 and
    127 OFFLINE. Then the text: a daemon that cannot be reached is OFFLINE, "not
    found" on a read of one object is MISSING, 401/403/permission is REJECTED.
    Anything else is CONTRACT.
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
    return AoFault.CONTRACT


def output_text(result: CmdResult) -> str:
    return f"{result.stderr}\n{result.stdout}".lower()


def cmd_detail(result: CmdResult) -> str:
    """The first line a failed command printed, or its exit code."""
    detail = result.stderr.strip() or result.stdout.strip()
    if detail:
        return detail.splitlines()[0]
    return f"exit code {result.returncode}"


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

    OFFLINE and TRANSIENT stop it as `DaemonOffline`; the rest as a contract error.
    The AO version is asked only for a contract error, as before.
    """
    if err.fault in (AoFault.OFFLINE, AoFault.TRANSIENT):
        return DaemonOffline(reason=err.detail)
    return CliContractError(
        ao_version=ao_version(),
        command=err.rendered,
        detail=err.detail,
        project_id=project_id,
        session_id=session_id,
    )


def read_ao_version(runner: CommandRunner, ao_bin: str, timeout: float) -> str:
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
    """Runs AO commands through the guard and answers a value or an `AoError`."""

    def __init__(self, runner: CommandRunner, ao_bin: str, timeout: float) -> None:
        self.runner = runner
        self.ao_bin = ao_bin
        self.timeout = timeout
        self._version: str | None = None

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
    ) -> Any | AoError:
        """Run a read and decode its JSON; `want_object` also rejects a non-object."""
        tokens = render(template, args)
        argv = [self.ao_bin, *tokens[1:]]
        res = run_guarded(self.runner, argv, self.timeout, scope="read")
        return self._decode(template, " ".join(tokens), res, item_scoped=item_scoped,
                            want_object=want_object)

    def set_config(self, argv: list[str]) -> Any | AoError:
        """Run `ao project set-config <project> ... --json`, built and validated by `rules`."""
        rendered = " ".join(render(SET_CONFIG_CMD, [argv[3]]))
        res = run_guarded(self.runner, argv, self.timeout, scope="rules_sync")
        return self._decode(SET_CONFIG_CMD, rendered, res, item_scoped=False, want_object=True)

    def send(self, argv: list[str], *, timeout: float) -> CmdResult:
        """Run an `ao send` argv that `ActionGuard` built."""
        return run_guarded(self.runner, argv, timeout, scope="send")

    def contract(
        self,
        template: str,
        args: Sequence[str],
        detail: str,
        *,
        project_id: str | None = None,
        session_id: str | None = None,
    ) -> CliContractError:
        """A command that succeeded but answered in a shape Timbre does not know."""
        return CliContractError(
            ao_version=self.version,
            command=" ".join(render(template, args)),
            detail=detail,
            project_id=project_id,
            session_id=session_id,
        )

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
