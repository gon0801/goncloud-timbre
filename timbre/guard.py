"""Centralized allowlisted command executor for goncloud-timbre.

This is the ONLY module in the package permitted to import or invoke `subprocess`.
Every external process invocation is validated against a strict per-scope allowlist
with `shell=False` before execution.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
import ntpath
import os
import re
import subprocess
import sys
from typing import Literal, get_args

from timbre.models import MAX_NOTICE_LEN, NOTICE_PREFIX, SessionSnapshot

CommandScope = Literal["read", "send", "notify", "rules_sync", "autostart"]

VALID_COMMAND_SCOPES: frozenset[str] = frozenset(get_args(CommandScope))

_GH_PR_JSON_FIELDS = "number,state,headRefOid,updatedAt,statusCheckRollup"
# `gh pr list` stops at 30 PRs unless told otherwise. A response that reaches this limit may
# be incomplete, so the reader treats it as unread instead of as "these are all the open PRs".
GH_PR_LIST_LIMIT = 200
_ALLOWED_RULES_SYNC_FLAGS: frozenset[str] = frozenset(
    {"--orchestrator-rules", "--agent-rules"}
)
ALLOWED_SSH_HOSTS: frozenset[str] = frozenset({"goncloud", "claw@goncloud"})
ALLOWED_LAUNCHD_LABELS: frozenset[str] = frozenset({"ai.goncloud.timbre"})
ALLOWED_WINDOWS_TASKS: frozenset[str] = frozenset({"GoncloudTimbre"})
_ALLOWED_PYTHON_BINS: frozenset[str] = frozenset({"pyw", "pythonw", "python", "python3"})
_FORBIDDEN_TR_CHARS: frozenset[str] = frozenset("&|;><`\r\n\x00")

_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CONNECT_TIMEOUT_RE = re.compile(r"^ConnectTimeout=\d+$")
_LAUNCHCTL_BOOTOUT_RE = re.compile(r"^gui/\d+/[^/\s]+$")
_LAUNCHCTL_BOOTSTRAP_DOMAIN_RE = re.compile(r"^gui/\d+$")

_REMOTE_TG_SCRIPT = """
import html
import json
import sys
import urllib.error
import urllib.request

ENV_PATH = "/home/claw/.config/avisos/telegram.env"

def load_env(path):
    values = {}
    with open(path, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            values[key] = val
    return values

def main():
    env = load_env(ENV_PATH)
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        sys.stderr.write("missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID\\n")
        return 2

    payload = json.loads(sys.stdin.read())
    text = str(payload.get("text", ""))
    body = json.dumps(
        {
            "chat_id": chat_id,
            "text": html.escape(text, quote=False),
            "parse_mode": "HTML",
        },
        ensure_ascii=False,
    ).encode("utf-8")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if data.get("ok") is True:
                sys.stdout.write("ok\\n")
                return 0
            desc = str(data.get("description", "telegram api returned ok=false")).replace(token, "[REDACTED]")
            sys.stderr.write(desc + "\\n")
            return 1
    except urllib.error.HTTPError as exc:
        msg = f"http {exc.code}".replace(token, "[REDACTED]")
        sys.stderr.write(msg + "\\n")
        return 1
    except Exception as exc:
        msg = str(exc).replace(token, "[REDACTED]")
        sys.stderr.write(msg + "\\n")
        return 1

raise SystemExit(main())
""".strip()


class LockViolationError(RuntimeError):
    """Raised when an attempted command violates Timbre's hard-coded allowlist lock."""


@dataclass(frozen=True, slots=True)
class CmdResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[list[str], float], CmdResult]


WINDOWS_GIT_SSH_PATH = r"C:\Program Files\Git\usr\bin\ssh.exe"


def resolve_ssh_binary(
    *,
    platform: str | None = None,
    exists: Callable[[str], bool] | None = None,
) -> str:
    """Resolve ssh executable, preferring Git's ssh.exe on Windows to avoid Win32 OpenSSH pipe hangs."""
    active_platform = sys.platform if platform is None else platform
    active_exists = os.path.isfile if exists is None else exists
    if active_platform.startswith("win") and active_exists(WINDOWS_GIT_SSH_PATH):
        return WINDOWS_GIT_SSH_PATH
    return "ssh"


def remote_telegram_command() -> str:
    """Return the exact remote python3 command used to deliver Telegram alerts over SSH."""
    script_b64 = base64.b64encode(_REMOTE_TG_SCRIPT.encode("utf-8")).decode("ascii")
    return f"python3 -c \"import base64;exec(base64.b64decode('{script_b64}'))\""


def build_ssh_telegram_argv(ssh_host: str, timeout: float, *, ssh_bin: str | None = None) -> list[str]:
    """Build a shell-safe SSH argv that decodes and runs _REMOTE_TG_SCRIPT on the remote host."""
    return [
        resolve_ssh_binary() if ssh_bin is None else ssh_bin,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={int(timeout)}",
        ssh_host,
        remote_telegram_command(),
    ]


def format_cmdline(argv: Sequence[str]) -> str:
    """Format an argument sequence into a quoted command line without importing subprocess."""
    result: list[str] = []
    for arg in argv:
        bs_buf: list[str] = []
        if result:
            result.append(" ")
        needquote = (" " in arg) or ("\t" in arg) or not arg
        if needquote:
            result.append('"')
        for ch in arg:
            if ch == "\\":
                bs_buf.append(ch)
            elif ch == '"':
                result.append("\\" * (len(bs_buf) * 2))
                bs_buf = []
                result.append('\\"')
            else:
                if bs_buf:
                    result.extend(bs_buf)
                    bs_buf = []
                result.append(ch)
        if bs_buf:
            result.extend(bs_buf)
        if needquote:
            result.extend(bs_buf)
            result.append('"')
    return "".join(result)


def _normalize_binary(executable: str) -> str:
    raw = ntpath.basename(executable).lower()
    if raw.endswith(".exe"):
        return raw[:-4]
    return raw


def _is_non_empty_not_flag(value: str) -> bool:
    return bool(value.strip()) and not value.startswith("-")


def is_valid_github_repo(value: str) -> bool:
    if not _GITHUB_REPO_RE.fullmatch(value) or value.startswith("-"):
        return False
    owner, repo = value.split("/", 1)
    return owner not in {".", ".."} and repo not in {".", ".."}


def gh_pr_list_argv(gh_bin: str, repo: str) -> list[str]:
    """The one `gh pr list` argv the read scope allows, built next to its allowlist."""
    return [
        gh_bin,
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--limit",
        str(GH_PR_LIST_LIMIT),
        "--json",
        _GH_PR_JSON_FIELDS,
    ]


def _parse_windows_tr(tr_value: str) -> list[str] | None:
    if not tr_value or not tr_value.strip():
        return None
    if any(ch in _FORBIDDEN_TR_CHARS for ch in tr_value):
        return None
    tokens: list[str] = []
    buf: list[str] = []
    in_quotes = False
    token_started = False
    for ch in tr_value:
        if ch == '"':
            in_quotes = not in_quotes
            token_started = True
        elif ch in (" ", "\t") and not in_quotes:
            if token_started:
                tokens.append("".join(buf))
                buf = []
                token_started = False
        else:
            buf.append(ch)
            token_started = True
    if in_quotes:
        return None
    if token_started:
        tokens.append("".join(buf))
    return tokens


def _is_valid_schtasks_tr(tr_value: str) -> bool:
    tokens = _parse_windows_tr(tr_value)
    if tokens is None or len(tokens) not in (2, 4):
        return False
    if (
        not _is_non_empty_not_flag(tokens[0])
        or _normalize_binary(tokens[0]) not in _ALLOWED_PYTHON_BINS
    ):
        return False
    if (
        not _is_non_empty_not_flag(tokens[1])
        or ntpath.basename(tokens[1]).lower() != "run_tick.py"
    ):
        return False
    if len(tokens) == 4:
        return tokens[2] == "--state-dir" and _is_non_empty_not_flag(tokens[3])
    return True


def _validate_read(bin_name: str, args: list[str]) -> None:
    if bin_name == "ao":
        if args in (
            ["status", "--json"],
            ["version"],
            ["--version"],
            ["project", "ls", "--json"],
            ["session", "ls", "-a", "--include-terminated", "--json"],
        ):
            return
        if (
            len(args) == 4
            and args[0] == "project"
            and args[1] == "get"
            and _is_non_empty_not_flag(args[2])
            and args[3] == "--json"
        ):
            return
        if (
            len(args) == 4
            and args[0] == "review"
            and args[1] == "ls"
            and _is_non_empty_not_flag(args[2])
            and args[3] == "--json"
        ):
            return
        if (
            len(args) == 8
            and args[0] == "session"
            and args[1] == "get"
            and _is_non_empty_not_flag(args[2])
            and args[3] == "--transcript"
            and args[4].isdigit()
            and 1 <= int(args[4]) <= 500
            and args[5] == "--cap"
            and args[6].isdigit()
            and 0 <= int(args[6]) <= 1000000
            and args[7] == "--json"
        ):
            return
        raise LockViolationError(f"forbidden ao command in 'read' scope: {args!r}")

    if bin_name == "gh":
        if (
            len(args) == 10
            and is_valid_github_repo(args[3])
            and args == gh_pr_list_argv("gh", args[3])[1:]
        ):
            return
        raise LockViolationError(f"forbidden gh command in 'read' scope: {args!r}")

    raise LockViolationError(f"binary {bin_name!r} is forbidden in 'read' scope")


def _validate_send(bin_name: str, args: list[str]) -> None:
    if bin_name != "ao":
        raise LockViolationError(f"binary {bin_name!r} is forbidden in 'send' scope")

    if (
        len(args) == 7
        and args[0] == "send"
        and args[1] == "--session"
        and _is_non_empty_not_flag(args[2])
        and args[3] == "--steer"
        and args[4] == "--client-message-id"
        and _is_non_empty_not_flag(args[5])
        and args[6] == "--recover-only"
    ):
        return

    if (
        len(args) == 8
        and args[0] == "send"
        and args[1] == "--session"
        and _is_non_empty_not_flag(args[2])
        and args[3] == "--steer"
        and args[4] == "--client-message-id"
        and _is_non_empty_not_flag(args[5])
        and args[6] == "--message"
        and args[7].startswith(NOTICE_PREFIX)
        and len(args[7]) <= MAX_NOTICE_LEN
    ):
        return

    raise LockViolationError(f"forbidden ao command in 'send' scope: {args!r}")


def _validate_rules_sync(bin_name: str, args: list[str]) -> None:
    if bin_name != "ao":
        raise LockViolationError(f"binary {bin_name!r} is forbidden in 'rules_sync' scope")

    if (
        len(args) not in (6, 8)
        or args[0] != "project"
        or args[1] != "set-config"
        or not _is_non_empty_not_flag(args[2])
        or args[-1] != "--json"
    ):
        raise LockViolationError(f"forbidden ao command in 'rules_sync' scope: {args!r}")

    middle = args[3:-1]
    seen_flags: set[str] = set()
    for idx in range(0, len(middle), 2):
        flag = middle[idx]
        if flag not in _ALLOWED_RULES_SYNC_FLAGS:
            raise LockViolationError(
                f"forbidden flag {flag!r} in 'rules_sync' scope; "
                f"allowed={sorted(_ALLOWED_RULES_SYNC_FLAGS)}"
            )
        if flag in seen_flags:
            raise LockViolationError(f"duplicate flag {flag!r} in 'rules_sync' scope")
        seen_flags.add(flag)

    if not seen_flags:
        raise LockViolationError("rules_sync requires at least one allowed rule flag")


def _validate_notify(bin_name: str, args: list[str]) -> None:
    if bin_name != "ssh":
        raise LockViolationError(f"binary {bin_name!r} is forbidden in 'notify' scope")

    if len(args) != 6:
        raise LockViolationError(f"forbidden ssh command shape in 'notify' scope: {args!r}")

    if args[0] != "-o" or args[1] != "BatchMode=yes":
        raise LockViolationError("ssh in 'notify' scope must enforce '-o BatchMode=yes'")

    if args[2] != "-o" or not _CONNECT_TIMEOUT_RE.fullmatch(args[3]):
        raise LockViolationError("ssh in 'notify' scope must enforce '-o ConnectTimeout=<digits>'")

    host = args[4]
    if host not in ALLOWED_SSH_HOSTS:
        raise LockViolationError(
            f"invalid ssh host in 'notify' scope: {host!r}; allowed={sorted(ALLOWED_SSH_HOSTS)}"
        )

    if args[5] != remote_telegram_command():
        raise LockViolationError(
            "ssh remote command in 'notify' scope must match remote_telegram_command() verbatim"
        )


def _validate_autostart(bin_name: str, args: list[str]) -> None:
    if bin_name == "launchctl":
        if (
            len(args) == 2
            and args[0] == "bootout"
            and _LAUNCHCTL_BOOTOUT_RE.fullmatch(args[1]) is not None
            and args[1].rsplit("/", 1)[1] in ALLOWED_LAUNCHD_LABELS
        ):
            return
        if (
            len(args) == 3
            and args[0] == "bootstrap"
            and _LAUNCHCTL_BOOTSTRAP_DOMAIN_RE.fullmatch(args[1]) is not None
            and args[2].startswith("/")
            and ".." not in args[2].split("/")
            and "\r" not in args[2]
            and "\n" not in args[2]
            and "\x00" not in args[2]
            and any(
                args[2].endswith(f"/Library/LaunchAgents/{label}.plist")
                for label in ALLOWED_LAUNCHD_LABELS
            )
        ):
            return
        raise LockViolationError(f"forbidden launchctl command in 'autostart' scope: {args!r}")

    if bin_name == "schtasks":
        if (
            len(args) == 12
            and args[:9]
            == ["/Create", "/F", "/SC", "MINUTE", "/MO", "1", "/RL", "LIMITED", "/TN"]
            and args[9] in ALLOWED_WINDOWS_TASKS
            and args[10] == "/TR"
            and _is_valid_schtasks_tr(args[11])
        ):
            return
        if (
            len(args) == 4
            and args[:3] == ["/Delete", "/F", "/TN"]
            and args[3] in ALLOWED_WINDOWS_TASKS
        ):
            return
        raise LockViolationError(f"forbidden schtasks command in 'autostart' scope: {args!r}")

    raise LockViolationError(f"binary {bin_name!r} is forbidden in 'autostart' scope")


# One validator per scope; the Literal's own values are the only scope names.
_VALIDATORS: dict[CommandScope, Callable[[str, list[str]], None]] = {
    "read": _validate_read,
    "send": _validate_send,
    "rules_sync": _validate_rules_sync,
    "notify": _validate_notify,
    "autostart": _validate_autostart,
}


def validate_command(
    cmd: Sequence[str],
    *,
    scope: CommandScope,
    shell: bool = False,
) -> None:
    """Validate that `cmd` is strictly allowlisted for `scope` and never uses `shell=True`."""
    if shell:
        raise LockViolationError("shell=True is forbidden")

    if isinstance(cmd, (str, bytes)) or not isinstance(cmd, Sequence) or len(cmd) == 0:
        raise LockViolationError("command must be a non-empty sequence of strings")

    for idx, token in enumerate(cmd):
        if not isinstance(token, str):
            raise LockViolationError(f"command argument at index {idx} must be a string")

    if not cmd[0].strip():
        raise LockViolationError("command binary must be a non-empty string")

    if scope not in VALID_COMMAND_SCOPES:
        raise LockViolationError(f"unknown command scope: {scope!r}")

    bin_name = _normalize_binary(cmd[0])
    args = list(cmd[1:])

    _VALIDATORS[scope](bin_name, args)


def execute_guarded(
    cmd: list[str],
    timeout: float,
    *,
    scope: CommandScope,
    stdin_text: str | None = None,
    shell: bool = False,
) -> CmdResult:
    """Validate `cmd` against `scope` and execute it directly with `shell=False`."""
    validate_command(cmd, scope=scope, shell=shell)
    return _run(cmd, timeout, stdin_text=stdin_text)


def _run(cmd: list[str], timeout: float, *, stdin_text: str | None = None) -> CmdResult:
    """Run a command the guard already validated; the one place `subprocess.run` is called."""
    platform_kwargs: dict[str, int] = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
        if sys.platform == "win32"
        else {}
    )
    try:
        completed = subprocess.run(
            cmd,
            shell=False,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **platform_kwargs,
        )
        return CmdResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )
    except FileNotFoundError as exc:
        return CmdResult(
            returncode=127,
            stdout="",
            stderr=f"executable not found: {cmd[0]} ({exc})",
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        return CmdResult(
            returncode=124,
            stdout=stdout,
            stderr=f"command timed out after {timeout}s: {' '.join(cmd)}",
        )
    except OSError as exc:
        return CmdResult(
            returncode=126,
            stdout="",
            stderr=f"os error executing {cmd[0]}: {exc}",
        )


def run_guarded(
    runner: CommandRunner | None,
    cmd: list[str],
    timeout: float,
    *,
    scope: CommandScope,
) -> CmdResult:
    """Validate `cmd` for `scope` once, then dispatch to `runner` (or the executor)."""
    validate_command(cmd, scope=scope, shell=False)
    if runner is None:
        return _run(cmd, timeout)
    return runner(cmd, timeout)


class ActionGuard:
    """Hard-coded capability lock restricting Timbre to `ao send` on live orchestrators.

    It lives here, next to the allowlist, so the only place that can build an `ao
    send` argv is the same module that validates it (plan §3.6). `outlets.RealOutlet`
    is the one caller of `AoClient.send`.
    """

    ALLOWED_AO_SUBCOMMANDS: frozenset[str] = frozenset({"send"})

    def __init__(self, sessions: Sequence[SessionSnapshot]) -> None:
        self._sessions: dict[str, SessionSnapshot] = {s.id: s for s in sessions}

    @classmethod
    def assert_allowed_subcommand(cls, subcommand: str) -> None:
        if subcommand not in cls.ALLOWED_AO_SUBCOMMANDS:
            raise LockViolationError(
                f"AO subcommand {subcommand!r} is forbidden; allowed={sorted(cls.ALLOWED_AO_SUBCOMMANDS)}"
            )

    def build_ao_send_argv(
        self,
        ao_bin: str,
        session_id: str,
        message: str,
        *,
        client_message_id: str,
        recover_only: bool = False,
    ) -> list[str]:
        if not isinstance(ao_bin, str) or not ao_bin.strip():
            raise LockViolationError("ao_bin must be a non-empty string")

        session = self._sessions.get(session_id)
        if session is None:
            raise LockViolationError(f"session {session_id!r} not found in current Foto")
        if session.role != "orchestrator":
            raise LockViolationError(
                f"session {session_id!r} has role {session.role!r}; only 'orchestrator' is allowed"
            )
        if session.is_terminated:
            raise LockViolationError(
                f"session {session_id!r} is terminated; cannot send to terminated orchestrator"
            )

        if not isinstance(client_message_id, str) or not client_message_id.strip():
            raise LockViolationError("client_message_id must be a non-empty string")

        if recover_only:
            argv = [
                ao_bin,
                "send",
                "--session",
                session_id,
                "--steer",
                "--client-message-id",
                client_message_id,
                "--recover-only",
            ]
        else:
            if not isinstance(message, str) or not message.startswith(NOTICE_PREFIX):
                raise LockViolationError(
                    f"message must start with {NOTICE_PREFIX!r}"
                )
            if len(message) > MAX_NOTICE_LEN:
                raise LockViolationError(
                    f"message length {len(message)} exceeds max {MAX_NOTICE_LEN}"
                )
            argv = [
                ao_bin,
                "send",
                "--session",
                session_id,
                "--steer",
                "--client-message-id",
                client_message_id,
                "--message",
                message,
            ]

        self.assert_allowed_subcommand(argv[1])
        return argv


@dataclass(frozen=True, slots=True)
class NotifyResult:
    """What the Telegram channel answered: delivered, or why not."""

    ok: bool
    detail: str


Notifier = Callable[[str], NotifyResult]


# The remote Telegram script waits up to 10s on `urlopen` on top of SSH's `ConnectTimeout`,
# plus process startup overhead under Windows CPU load; keep the outer process timeout above both.
SSH_TELEGRAM_PROCESS_MARGIN_SECONDS = 15.0


def make_ssh_telegram_notifier(
    ssh_host: str = "goncloud",
    timeout: float = 10.0,
) -> Notifier:
    """Create a Notifier that delivers HTML-escaped Telegram alerts via SSH on goncloud.

    It lives here because it is the other thing that runs a process, and this module is
    the only one allowed to: the allowlist already owns the ssh argv and the remote
    script (plan §3.6).
    """

    def _notify(text: str) -> NotifyResult:
        cmd = build_ssh_telegram_argv(ssh_host, timeout)
        completed = execute_guarded(
            cmd,
            timeout + SSH_TELEGRAM_PROCESS_MARGIN_SECONDS,
            scope="notify",
            stdin_text=json.dumps({"text": text}, ensure_ascii=False),
        )
        if completed.returncode == 0:
            return NotifyResult(ok=True, detail=completed.stdout.strip() or "ok")
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"
        return NotifyResult(ok=False, detail=detail.splitlines()[0])

    return _notify
