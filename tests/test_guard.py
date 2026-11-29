"""Tests for the centralized allowlisted command executor in timbre/guard.py."""

from __future__ import annotations

import ast
from pathlib import Path
import subprocess
import unittest
from unittest import mock

import timbre
import timbre.dispatch as dispatch_mod
from timbre.guard import (
    VALID_COMMAND_SCOPES,
    WINDOWS_GIT_SSH_PATH,
    CmdResult,
    CommandScope,
    LockViolationError,
    build_ssh_telegram_argv,
    execute_guarded,
    format_cmdline,
    remote_telegram_command,
    resolve_ssh_binary,
    run_guarded,
    run_subprocess,
    validate_command,
)
import timbre.lector as lector_mod

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestGuardRejections(unittest.TestCase):
    """Pedido 06 Prueba (a): every forbidden command is rejected without execution."""

    def test_rejects_all_forbidden_commands_without_calling_runner_or_subprocess(self) -> None:
        forbidden_cases: list[tuple[str, list[str], CommandScope, bool]] = [
            # 1. ao session kill
            ("ao_session_kill", ["ao", "session", "kill", "s1"], "read", False),
            ("ao_session_kill_send", ["ao", "session", "kill", "s1"], "send", False),
            # 2. ao session restore
            ("ao_session_restore", ["ao", "session", "restore", "s1"], "read", False),
            ("ao_session_restore_send", ["ao", "session", "restore", "s1"], "send", False),
            # 3. ao spawn
            ("ao_spawn", ["ao", "spawn", "--project", "p", "--name", "x"], "read", False),
            ("ao_spawn_send", ["ao", "spawn", "--project", "p", "--name", "x"], "send", False),
            # 4. ao automation ls
            ("ao_automation_ls", ["ao", "automation", "ls"], "read", False),
            # 5. gh pr merge
            ("gh_pr_merge", ["gh", "pr", "merge", "712"], "read", False),
            # 6. ao project set-config --config-json (even in rules_sync!)
            (
                "set_config_json_in_rules_sync",
                ["ao", "project", "set-config", "p", "--config-json", "{}", "--json"],
                "rules_sync",
                False,
            ),
            # 7. ao project set-config --clear (even in rules_sync!)
            (
                "set_config_clear_in_rules_sync",
                ["ao", "project", "set-config", "p", "--clear", "--json"],
                "rules_sync",
                False,
            ),
            # 8. ao project set-config --orchestrator-rules outside rules_sync
            (
                "set_config_in_read",
                ["ao", "project", "set-config", "p", "--orchestrator-rules", "x", "--json"],
                "read",
                False,
            ),
            (
                "set_config_in_send",
                ["ao", "project", "set-config", "p", "--orchestrator-rules", "x", "--json"],
                "send",
                False,
            ),
            (
                "set_config_in_notify",
                ["ao", "project", "set-config", "p", "--orchestrator-rules", "x", "--json"],
                "notify",
                False,
            ),
            (
                "set_config_in_autostart",
                ["ao", "project", "set-config", "p", "--orchestrator-rules", "x", "--json"],
                "autostart",
                False,
            ),
            # 9. arbitrary SSH rm -rf on goncloud in notify scope
            (
                "ssh_rm_rf",
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "goncloud", "rm -rf /"],
                "notify",
                False,
            ),
            # 10. arbitrary SSH cat /etc/passwd on goncloud in notify scope
            (
                "ssh_cat_passwd",
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=10",
                    "goncloud",
                    "cat /etc/passwd",
                ],
                "notify",
                False,
            ),
            # 11. shell=True even on an otherwise valid command
            ("shell_true_valid_ao_status", ["ao", "status", "--json"], "read", True),
            # 12. ao send in read scope (wrong scope)
            (
                "ao_send_in_read",
                [
                    "ao",
                    "send",
                    "--session",
                    "s1",
                    "--steer",
                    "--client-message-id",
                    "cid-1",
                    "--message",
                    "[TIMBRE] F1 (p): idle",
                ],
                "read",
                False,
            ),
            # 13. schtasks /Create with /RL HIGHEST (non-LIMITED privilege)
            (
                "schtasks_rl_highest",
                [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "MINUTE",
                    "/MO",
                    "1",
                    "/RL",
                    "HIGHEST",
                    "/TN",
                    "GoncloudTimbre",
                    "/TR",
                    '"pyw.exe" "C:\\dev\\goncloud-timbre\\run_tick.py"',
                ],
                "autostart",
                False,
            ),
        ]

        called: list[list[str]] = []

        def spy_runner(cmd: list[str], timeout: float) -> CmdResult:
            called.append(cmd)
            return CmdResult(0, "", "")

        rejected = 0
        with mock.patch("timbre.guard.subprocess.run") as mock_subproc:
            for name, argv, scope, use_shell in forbidden_cases:
                with self.subTest(case=name):
                    with self.assertRaises(LockViolationError):
                        execute_guarded(argv, 5.0, scope=scope, shell=use_shell)
                    if not use_shell:
                        with self.assertRaises(LockViolationError):
                            run_guarded(spy_runner, argv, 5.0, scope=scope)
                    rejected += 1

            self.assertEqual(rejected, len(forbidden_cases))
            self.assertEqual(called, [])
            mock_subproc.assert_not_called()

    def test_rejects_malformed_and_edge_case_commands(self) -> None:
        tg_cmd = remote_telegram_command()
        bad_cases: list[tuple[str, object, CommandScope]] = [
            ("empty_list", [], "read"),
            ("raw_string", "ao status --json", "read"),
            ("non_string_arg", ["ao", "status", 123], "read"),
            ("blank_binary", ["   ", "status", "--json"], "read"),
            ("unknown_binary", ["bash", "-c", "echo hi"], "read"),
            ("ao_project_get_flag", ["ao", "project", "get", "--all", "--json"], "read"),
            ("ao_session_get_zero_transcript", ["ao", "session", "get", "s1", "--transcript", "0", "--cap", "200", "--json"], "read"),
            ("ao_session_get_missing_cap", ["ao", "session", "get", "s1", "--transcript", "20", "--json"], "read"),
            ("ao_session_get_in_send_scope", ["ao", "session", "get", "s1", "--transcript", "20", "--cap", "200", "--json"], "send"),
            ("gh_bad_repo", ["gh", "pr", "list", "--repo", "--evil", "--state", "open", "--json", "number,state,headRefOid,updatedAt,statusCheckRollup"], "read"),
            ("gh_wrong_state", ["gh", "pr", "list", "--repo", "gon/repo", "--state", "all", "--json", "number,state,headRefOid,updatedAt,statusCheckRollup"], "read"),
            ("gh_wrong_limit", ["gh", "pr", "list", "--repo", "gon/repo", "--state", "open", "--limit", "999", "--json", "number,state,headRefOid,updatedAt,statusCheckRollup"], "read"),
            ("send_missing_prefix", ["ao", "send", "--session", "s1", "--steer", "--client-message-id", "c1", "--message", "no prefix"], "send"),
            ("send_too_long", ["ao", "send", "--session", "s1", "--steer", "--client-message-id", "c1", "--message", "[TIMBRE] " + "x" * 400], "send"),
            ("rules_sync_duplicate_flag", ["ao", "project", "set-config", "p", "--orchestrator-rules", "a", "--orchestrator-rules", "b", "--json"], "rules_sync"),
            ("rules_sync_unknown_flag", ["ao", "project", "set-config", "p", "--name", "evil", "--json"], "rules_sync"),
            ("rules_sync_no_flags", ["ao", "project", "set-config", "p", "--json"], "rules_sync"),
            ("ssh_host_starts_with_dash", ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-oProxyCommand=id", tg_cmd], "notify"),
            ("ssh_host_whitespace", ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "goncloud evil", tg_cmd], "notify"),
            ("ssh_host_other_server", ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "other-host", tg_cmd], "notify"),
            ("ssh_non_digit_timeout", ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10;id", "goncloud", tg_cmd], "notify"),
            ("ssh_modified_remote_cmd", ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "goncloud", tg_cmd + "; id"], "notify"),
            ("launchctl_arbitrary", ["launchctl", "load", "/tmp/evil.plist"], "autostart"),
            ("launchctl_non_plist", ["launchctl", "bootstrap", "gui/501", "/tmp/evil.sh"], "autostart"),
            ("schtasks_missing_run_tick", ["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "1", "/RL", "LIMITED", "/TN", "GoncloudTimbre", "/TR", "calc.exe"], "autostart"),
            ("schtasks_query", ["schtasks", "/Query", "/TN", "GoncloudTimbre"], "autostart"),
        ]

        for name, argv, scope in bad_cases:
            with self.subTest(case=name):
                with self.assertRaises(LockViolationError):
                    validate_command(argv, scope=scope)  # type: ignore[arg-type]

        with self.assertRaises(LockViolationError):
            validate_command(["ao", "status", "--json"], scope="unknown")  # type: ignore[arg-type]

    def test_autostart_rejects_schtasks_tr_injection_and_non_timbre_targets(self) -> None:
        bad_autostart_cases: list[tuple[str, list[str]]] = [
            (
                "schtasks_powershell_comment_tr",
                [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "MINUTE",
                    "/MO",
                    "1",
                    "/RL",
                    "LIMITED",
                    "/TN",
                    "GoncloudTimbre",
                    "/TR",
                    "powershell.exe -NoP -Command calc.exe # run_tick.py",
                ],
            ),
            (
                "schtasks_cmd_chain_tr",
                [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "MINUTE",
                    "/MO",
                    "1",
                    "/RL",
                    "LIMITED",
                    "/TN",
                    "GoncloudTimbre",
                    "/TR",
                    'cmd.exe /c "whoami" & rem run_tick.py',
                ],
            ),
            (
                "schtasks_non_timbre_task_name",
                [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "MINUTE",
                    "/MO",
                    "1",
                    "/RL",
                    "LIMITED",
                    "/TN",
                    "OtherTask",
                    "/TR",
                    '"pyw.exe" "C:\\dev\\goncloud-timbre\\run_tick.py"',
                ],
            ),
            (
                "schtasks_extra_flag",
                [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "MINUTE",
                    "/MO",
                    "1",
                    "/RL",
                    "LIMITED",
                    "/TN",
                    "GoncloudTimbre",
                    "/TR",
                    '"pythonw.exe" "C:\\dev\\run_tick.py" --state-dir "C:\\tmp\\s" --extra',
                ],
            ),
            (
                "schtasks_delete_defender_task",
                ["schtasks", "/Delete", "/F", "/TN", r"\Microsoft\Windows\Defender\ScheduledScan"],
            ),
            (
                "launchctl_bootout_finder",
                ["launchctl", "bootout", "gui/501/com.apple.Finder"],
            ),
            (
                "launchctl_bootstrap_tmp_plist",
                ["launchctl", "bootstrap", "gui/501", "/tmp/attacker.plist"],
            ),
            (
                "launchctl_bootstrap_dotdot_traversal",
                [
                    "launchctl",
                    "bootstrap",
                    "gui/501",
                    "/Users/dn/Library/LaunchAgents/../evil/ai.goncloud.timbre.plist",
                ],
            ),
            (
                "launchctl_bootstrap_dotdot_prefix_traversal",
                [
                    "launchctl",
                    "bootstrap",
                    "gui/501",
                    "/Users/dn/../tmp/Library/LaunchAgents/ai.goncloud.timbre.plist",
                ],
            ),
        ]

        for name, argv in bad_autostart_cases:
            with self.subTest(case=name):
                with self.assertRaises(LockViolationError):
                    validate_command(argv, scope="autostart")

    def test_autostart_accepts_quoted_windows_paths_with_spaces(self) -> None:
        base_cmd = [
            "schtasks",
            "/Create",
            "/F",
            "/SC",
            "MINUTE",
            "/MO",
            "1",
            "/RL",
            "LIMITED",
            "/TN",
            "GoncloudTimbre",
            "/TR",
            (
                '"C:\\Program Files\\Python314\\pythonw.exe" '
                '"C:\\Users\\David N\\dev\\goncloud-timbre\\run_tick.py" '
                '--state-dir "C:\\Users\\David N\\AppData\\Local\\timbre"'
            ),
        ]
        validate_command(base_cmd, scope="autostart")

        tr_valid = base_cmd[-1]
        for label, bad_tr in [
            ("amp_outside_quotes", tr_valid + " & calc.exe"),
            ("amp_inside_quotes", tr_valid[:-1] + ' & calc.exe"'),
            ("pipe_outside_quotes", tr_valid + " | calc.exe"),
            ("pipe_inside_quotes", tr_valid[:-1] + '|calc.exe"'),
            ("semicolon_inside_quotes", tr_valid[:-1] + ';calc.exe"'),
            ("redirect_gt_inside_quotes", tr_valid[:-1] + '>out.txt"'),
            ("redirect_lt_inside_quotes", tr_valid[:-1] + '<in.txt"'),
            ("newline_inside_quotes", tr_valid[:-1] + '\ncalc.exe"'),
            ("newline_outside_quotes", tr_valid + "\ncalc.exe"),
            ("unclosed_quote", tr_valid[:-1]),
        ]:
            with self.subTest(case=label):
                with self.assertRaises(LockViolationError):
                    validate_command([*base_cmd[:-1], bad_tr], scope="autostart")

    def test_run_subprocess_defaults_to_read_scope_fail_closed(self) -> None:
        with mock.patch("timbre.guard.subprocess.run") as mock_subproc:
            with self.assertRaises(LockViolationError):
                run_subprocess(
                    [
                        "ao",
                        "send",
                        "--session",
                        "s1",
                        "--steer",
                        "--client-message-id",
                        "cid-1",
                        "--recover-only",
                    ],
                    10.0,
                )
            with self.assertRaises(LockViolationError):
                run_subprocess(["ao", "status", "--json"], 10.0, shell=True)
            mock_subproc.assert_not_called()


class TestGuardAllowlistAndExecution(unittest.TestCase):
    """Valid commands pass validation across POSIX and Windows binary paths and scopes."""

    def test_accepts_all_valid_commands_per_scope(self) -> None:
        valid_cases: list[tuple[str, list[str], CommandScope]] = [
            ("read_ao_status_posix", ["/Applications/Agent Orchestrator.app/Contents/Resources/daemon/ao", "status", "--json"], "read"),
            ("read_ao_status_win", [r"C:\Users\dn\AppData\Local\Programs\agent-orchestrator\resources\daemon\AO.EXE", "status", "--json"], "read"),
            ("read_ao_version", ["ao", "version"], "read"),
            ("read_ao_dash_version", ["ao", "--version"], "read"),
            ("read_ao_project_ls", ["ao", "project", "ls", "--json"], "read"),
            ("read_ao_project_get", ["ao", "project", "get", "goncloud-timbre", "--json"], "read"),
            ("read_ao_session_ls", ["ao", "session", "ls", "-a", "--include-terminated", "--json"], "read"),
            ("read_ao_session_get", ["ao", "session", "get", "sess-123", "--transcript", "20", "--cap", "200", "--json"], "read"),
            ("read_ao_review_ls", ["ao", "review", "ls", "sess-123", "--json"], "read"),
            (
                "read_gh_pr_list_win",
                [
                    r"C:\Program Files\GitHub CLI\gh.exe",
                    "pr",
                    "list",
                    "--repo",
                    "gon0801/goncloud-timbre",
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number,state,headRefOid,updatedAt,statusCheckRollup",
                ],
                "read",
            ),
            (
                "send_recover_only",
                [
                    "/bin/ao",
                    "send",
                    "--session",
                    "orch-1",
                    "--steer",
                    "--client-message-id",
                    "0123456789abcdef01234567",
                    "--recover-only",
                ],
                "send",
            ),
            (
                "send_message",
                [
                    "ao.exe",
                    "send",
                    "--session",
                    "orch-1",
                    "--steer",
                    "--client-message-id",
                    "0123456789abcdef01234567",
                    "--message",
                    "[TIMBRE] F1_worker_idle (p): worker w1 idle",
                ],
                "send",
            ),
            (
                "rules_sync_orch_only",
                ["ao", "project", "set-config", "proj-1", "--orchestrator-rules", "rules text", "--json"],
                "rules_sync",
            ),
            (
                "rules_sync_agent_only",
                ["ao", "project", "set-config", "proj-1", "--agent-rules", "worker text", "--json"],
                "rules_sync",
            ),
            (
                "rules_sync_both",
                [
                    "/bin/ao",
                    "project",
                    "set-config",
                    "proj-1",
                    "--orchestrator-rules",
                    "orch",
                    "--agent-rules",
                    "agent",
                    "--json",
                ],
                "rules_sync",
            ),
            ("notify_ssh_telegram", build_ssh_telegram_argv("goncloud", 10.0), "notify"),
            ("notify_ssh_telegram_win_git", build_ssh_telegram_argv("goncloud", 10.0, ssh_bin=WINDOWS_GIT_SSH_PATH), "notify"),
            ("autostart_launchctl_bootout", ["launchctl", "bootout", "gui/501/ai.goncloud.timbre"], "autostart"),
            (
                "autostart_launchctl_bootstrap",
                ["launchctl", "bootstrap", "gui/501", "/Users/dn/Library/LaunchAgents/ai.goncloud.timbre.plist"],
                "autostart",
            ),
            (
                "autostart_schtasks_create",
                [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "MINUTE",
                    "/MO",
                    "1",
                    "/RL",
                    "LIMITED",
                    "/TN",
                    "GoncloudTimbre",
                    "/TR",
                    '"pyw.exe" "C:\\dev\\goncloud-timbre\\run_tick.py"',
                ],
                "autostart",
            ),
            ("autostart_schtasks_delete", ["schtasks", "/Delete", "/F", "/TN", "GoncloudTimbre"], "autostart"),
        ]

        seen_scopes: set[str] = set()
        for name, argv, scope in valid_cases:
            with self.subTest(case=name):
                validate_command(argv, scope=scope)
                seen_scopes.add(scope)

        self.assertEqual(seen_scopes, set(VALID_COMMAND_SCOPES))

    def test_run_guarded_with_run_subprocess_dispatches_non_read_scope(self) -> None:
        send_argv = [
            "ao",
            "send",
            "--session",
            "orch-1",
            "--steer",
            "--client-message-id",
            "cid-1",
            "--recover-only",
        ]
        completed = subprocess.CompletedProcess(send_argv, 0, stdout="ok\n", stderr="")
        with mock.patch("timbre.guard.subprocess.run", return_value=completed) as mock_subproc:
            res = run_guarded(run_subprocess, send_argv, 15.0, scope="send")

        self.assertEqual(res, CmdResult(0, "ok\n", ""))
        mock_subproc.assert_called_once()
        _, kwargs = mock_subproc.call_args
        self.assertIs(kwargs["shell"], False)

    def test_format_cmdline_matches_subprocess_list2cmdline(self) -> None:
        samples = [
            ["schtasks", "/Create", "/TR", '"pyw.exe" "C:\\Users\\dn\\run_tick.py"'],
            ["ao", "project", "set-config", "p", "--orchestrator-rules", "line 1 \"quoted\" \\path\\", "--json"],
            ["cmd", "", "a\tb", r'x\"y'],
        ]
        for argv in samples:
            self.assertEqual(format_cmdline(argv), subprocess.list2cmdline(argv))

    def test_resolve_ssh_binary_prefers_git_ssh_on_windows(self) -> None:
        self.assertEqual(
            resolve_ssh_binary(platform="win32", exists=lambda p: p == WINDOWS_GIT_SSH_PATH),
            WINDOWS_GIT_SSH_PATH,
        )
        self.assertEqual(
            resolve_ssh_binary(platform="win32", exists=lambda _p: False),
            "ssh",
        )
        self.assertEqual(
            resolve_ssh_binary(platform="darwin", exists=lambda _p: True),
            "ssh",
        )

    def test_backward_compatible_reexports(self) -> None:
        self.assertIs(lector_mod.CmdResult, CmdResult)
        self.assertIs(lector_mod.run_subprocess, run_subprocess)
        self.assertIs(dispatch_mod.LockViolationError, LockViolationError)
        self.assertIs(dispatch_mod._build_ssh_telegram_argv, build_ssh_telegram_argv)
        self.assertIs(timbre.validate_command, validate_command)
        self.assertIs(timbre.run_guarded, run_guarded)
        self.assertIs(timbre.execute_guarded, execute_guarded)

    def test_windows_uses_create_no_window_to_prevent_console_flashes(self) -> None:
        fake_completed = mock.Mock(returncode=0, stdout="{}", stderr="")
        with (
            mock.patch("timbre.guard.sys.platform", "win32"),
            mock.patch("timbre.guard.subprocess.run", return_value=fake_completed) as m_run,
        ):
            res = execute_guarded(["ao", "status", "--json"], 5.0, scope="read")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(m_run.call_args.kwargs.get("creationflags"), 0x08000000)

        with (
            mock.patch("timbre.guard.sys.platform", "darwin"),
            mock.patch("timbre.guard.subprocess.run", return_value=fake_completed) as m_run,
        ):
            res = execute_guarded(["ao", "status", "--json"], 5.0, scope="read")
        self.assertEqual(res.returncode, 0)
        self.assertNotIn("creationflags", m_run.call_args.kwargs)


class TestStaticSubprocessAudit(unittest.TestCase):
    """Pedido 06 Prueba (b): ONLY timbre/guard.py may import or call subprocess."""

    def test_only_guard_py_imports_or_references_subprocess(self) -> None:
        target_files = sorted((REPO_ROOT / "timbre").glob("*.py")) + [REPO_ROOT / "run_tick.py"]
        self.assertGreater(len(target_files), 1)

        offenders: list[str] = []
        guard_seen = False

        for path in target_files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)

            imports_subprocess = False
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    if any(alias.name == "subprocess" or alias.name.startswith("subprocess.") for alias in node.names):
                        imports_subprocess = True
                elif isinstance(node, ast.ImportFrom):
                    if node.module and (node.module == "subprocess" or node.module.startswith("subprocess.")):
                        imports_subprocess = True

            mentions_subprocess_call = "import subprocess" in source or "subprocess." in source

            if rel == "timbre/guard.py":
                guard_seen = True
                self.assertTrue(imports_subprocess, "timbre/guard.py must import subprocess")
            else:
                if imports_subprocess or mentions_subprocess_call:
                    offenders.append(rel)

        self.assertTrue(guard_seen, "timbre/guard.py not found")
        self.assertEqual(
            offenders,
            [],
            f"Files outside timbre/guard.py import or reference subprocess: {offenders}",
        )


if __name__ == "__main__":
    unittest.main()
