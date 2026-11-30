"""State, autostart, Telegram argv and the CLI streams."""

from __future__ import annotations

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from typing import Any

from timbre.autostart import (
    install_autostart,
    render_macos_plist,
    render_windows_schtasks_args,
    render_windows_uninstall_args,
    uninstall_autostart,
)
from timbre.cli import EXIT_CLI_CONTRACT_ERROR, EXIT_OK, main
from timbre.decide import fact_client_message_id, format_timbre_message
from timbre.delivery import NotifyResult
from timbre.guard import ActionGuard, LockViolationError, build_ssh_telegram_argv as _build_ssh_telegram_argv
from timbre.lector import CmdResult
from timbre.models import Hecho, SessionSnapshot, format_utc_timestamp, parse_utc_timestamp
from timbre.ledger import Ledger, QueuedAlert, WakeCheck
from timbre.tick import TickConfig, TickReport, run_tick
from timbre.quota import QuotaWait
from timbre.store import (
    OsLock,
    SilenceStore,
    atomic_write_json,
    default_state_dir,
)

import sys

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.timbre_fixtures import *  # noqa: E402,F401,F403


class TestStateAndCli(unittest.TestCase):
    def test_the_tick_records_the_commit_it_ran(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            world = FakeAoWorld(projects=[], sessions=[])
            notifier = FakeNotifier()
            report = run_tick(
                state_dir=state_dir,
                machine="gon-pc",
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                now=lambda: _utc(2026, 11, 24, 18, 5, 1),
            )
            # Let git itself name the head, so the check does not repeat the
            # reading code it is checking.
            root = Path(__file__).resolve().parent.parent
            git_head = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
            )
            if git_head.returncode == 0:
                self.assertEqual(report.code_commit, git_head.stdout.strip())
            self.assertEqual(report.to_dict()["code_commit"], report.code_commit)

            # The task log is the tick registry, so the commit has to be in the line.
            buf = io.StringIO()
            rc = main(
                ["tick", "--state-dir", str(state_dir), "--dry-run"],
                runner=world,
                notifier=notifier,
                ao_bin="ao",
                stdout=buf,
            )
            self.assertEqual(rc, EXIT_OK)
            self.assertIn(f"commit={report.code_commit or '-'}", buf.getvalue())

    def test_state_prune_and_default_state_dir(self) -> None:
        now = _utc(2026, 11, 22, 12, 0, 0)
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            _seed_state(
                state_dir,
                sent_keys={
                    "old": {
                        "status": "sent",
                        "updated_at": format_utc_timestamp(now - timedelta(days=8)),
                    },
                    "fresh": {
                        "status": "sent",
                        "updated_at": format_utc_timestamp(now - timedelta(days=1)),
                    },
                    "undated": {"status": "sent"},
                },
                covered_idle={"sess-old": format_utc_timestamp(now - timedelta(days=8))},
            )
            ledger = Ledger.load(state_dir / "state.json")
            ledger.prune(now)
            self.assertNotIn("old", ledger.marks)
            self.assertIn("fresh", ledger.marks)
            self.assertIn("undated", ledger.marks)
            self.assertIsNone(ledger.covered_spell("sess-old"))

        mac_dir = default_state_dir(platform="darwin", home=Path("/Users/demo"))
        self.assertEqual(mac_dir, Path("/Users/demo/.local/state/timbre"))
        win_dir = default_state_dir(
            platform="win32",
            env={"LOCALAPPDATA": r"C:\Users\demo\AppData\Local"},
            home=Path("/Users/demo"),
        )
        self.assertTrue(str(win_dir).endswith("timbre"))
        self.assertIn("AppData", str(win_dir))

    def test_silence_cli_add_ls_rm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)

            # Initially empty
            buf = io.StringIO()
            rc = main(["silence", "ls", "--state-dir", str(state_dir)], stdout=buf)
            self.assertEqual(rc, EXIT_OK)
            self.assertEqual(buf.getvalue().strip(), "(none)")

            # Add
            buf = io.StringIO()
            rc = main(
                ["silence", "add", "proj-x", "--reason", "maintenance", "--state-dir", str(state_dir)],
                stdout=buf,
            )
            self.assertEqual(rc, EXIT_OK)
            self.assertIn("proj-x", buf.getvalue())

            # List JSON
            buf = io.StringIO()
            rc = main(["silence", "ls", "--json", "--state-dir", str(state_dir)], stdout=buf)
            self.assertEqual(rc, EXIT_OK)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["entries"]["proj-x"]["reason"], "maintenance")

            # Remove
            buf = io.StringIO()
            rc = main(["silence", "rm", "proj-x", "--state-dir", str(state_dir)], stdout=buf)
            self.assertEqual(rc, EXIT_OK)

            # Remove again -> exit 1
            buf = io.StringIO()
            rc = main(["silence", "rm", "proj-x", "--state-dir", str(state_dir)], stdout=buf)
            self.assertEqual(rc, 1)

    def test_autostart_render_darwin_and_win32_and_dry_run_install(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "repo"
            state_dir = Path(td) / "state"
            home_dir = Path(td) / "home"

            # Direct render checks
            plist_xml = render_macos_plist(
                repo_dir=repo_dir,
                python_bin="/usr/bin/python3",
                state_dir=state_dir,
                home_dir=home_dir,
            )
            parsed = plistlib.loads(plist_xml.encode("utf-8"))
            self.assertEqual(parsed["Label"], "ai.goncloud.timbre")
            self.assertEqual(parsed["StartInterval"], 60)
            self.assertIs(parsed["RunAtLoad"], True)
            self.assertIn("/opt/homebrew/bin", parsed["EnvironmentVariables"]["PATH"])
            self.assertIn(".local/bin", parsed["EnvironmentVariables"]["PATH"])

            win_args = render_windows_schtasks_args(
                repo_dir=Path(r"C:\dev\goncloud-timbre"),
                state_dir=Path(r"C:\Users\ehven\AppData\Local\timbre"),
            )
            self.assertEqual(win_args[0], "schtasks")
            self.assertIn("/RL", win_args)
            self.assertEqual(win_args[win_args.index("/RL") + 1], "LIMITED")
            tr_val = win_args[win_args.index("/TR") + 1]
            self.assertIn("run_tick.py", tr_val)
            self.assertLess(len(tr_val), 261)
            self.assertEqual(render_windows_uninstall_args(), ["schtasks", "/Delete", "/F", "/TN", "GoncloudTimbre"])

            # CLI autostart render --platform darwin -> valid plist XML
            buf_mac = io.StringIO()
            rc_mac = main(
                [
                    "autostart",
                    "render",
                    "--platform",
                    "darwin",
                    "--repo-dir",
                    str(repo_dir),
                    "--state-dir",
                    str(state_dir),
                ],
                stdout=buf_mac,
            )
            self.assertEqual(rc_mac, EXIT_OK)
            cli_parsed = plistlib.loads(buf_mac.getvalue().encode("utf-8"))
            self.assertEqual(cli_parsed["StartInterval"], 60)
            # The CLI resolves --repo-dir only when rendering for its own platform; on a
            # Windows host a darwin render keeps the path as given (8.3 short names included).
            expected_dir = repo_dir.resolve() if sys.platform == "darwin" else repo_dir
            self.assertEqual(cli_parsed["WorkingDirectory"], str(expected_dir))

            # CLI autostart render --platform win32 -> contains /RL LIMITED
            buf_win = io.StringIO()
            rc_win = main(
                [
                    "autostart",
                    "render",
                    "--platform",
                    "win32",
                    "--repo-dir",
                    str(repo_dir),
                    "--state-dir",
                    str(state_dir),
                ],
                stdout=buf_win,
            )
            self.assertEqual(rc_win, EXIT_OK)
            self.assertIn("/RL LIMITED", buf_win.getvalue())

            # Dry-run install/uninstall touches zero files and invokes zero commands
            called: list[list[str]] = []

            def spy_runner(cmd: list[str], timeout: float) -> CmdResult:
                called.append(cmd)
                return CmdResult(0, "", "")

            res_mac = install_autostart(
                platform="darwin",
                repo_dir=repo_dir,
                state_dir=state_dir,
                home_dir=home_dir,
                dry_run=True,
                runner=spy_runner,
            )
            self.assertTrue(res_mac["ok"])
            self.assertEqual(called, [])
            self.assertFalse((home_dir / "Library" / "LaunchAgents").exists())

            res_win = uninstall_autostart(
                platform="win32",
                dry_run=True,
                runner=spy_runner,
            )
            self.assertTrue(res_win["ok"])
            self.assertEqual(called, [])

    def test_ssh_telegram_argv_is_single_line_shell_safe(self) -> None:
        argv = _build_ssh_telegram_argv("goncloud", 10.0)
        self.assertIn("ssh", argv[0].lower())
        self.assertIn("goncloud", argv)
        remote_cmd = argv[-1]
        self.assertNotIn("\n", remote_cmd)
        self.assertIn("base64.b64decode", remote_cmd)

    def test_run_tick_pythonw_silent_on_offline_and_logs_uncaught_traceback(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        run_tick_path = repo_root / "run_tick.py"

        # 1. Offline 3 times with sys.stdout=sys.stderr=None -> rc=0 and empty task.stdout.log
        with tempfile.TemporaryDirectory() as td:
            offline_driver = (
                "import runpy, sys\n"
                "import timbre.lector as lector\n"
                "lector.resolve_ao_binary = lambda **kw: None\n"
                f"sys.argv = [{str(run_tick_path)!r}, '--state-dir', {td!r}]\n"
                "sys.stdout = None\n"
                "sys.stderr = None\n"
                f"runpy.run_path({str(run_tick_path)!r}, run_name='__main__')\n"
            )
            for _ in range(3):
                completed = subprocess.run(
                    [sys.executable, "-c", offline_driver],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(completed.returncode, 0, msg=completed.stderr)

            stdout_log = (Path(td) / "task.stdout.log").read_text(encoding="utf-8")
            self.assertEqual(stdout_log, "")

        # 2. Uncaught RuntimeError with sys.stdout=sys.stderr=None -> rc=1 and traceback in task.stderr.log
        with tempfile.TemporaryDirectory() as td:
            crash_driver = (
                "import runpy, sys\n"
                "import timbre.cli as cli\n"
                "def _boom(*a, **kw):\n"
                "    raise RuntimeError('BOOM_TRACEBACK')\n"
                "cli.main = _boom\n"
                f"sys.argv = [{str(run_tick_path)!r}, '--state-dir', {td!r}]\n"
                "sys.stdout = None\n"
                "sys.stderr = None\n"
                f"runpy.run_path({str(run_tick_path)!r}, run_name='__main__')\n"
            )
            completed = subprocess.run(
                [sys.executable, "-c", crash_driver],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 1)
            stderr_log = (Path(td) / "task.stderr.log").read_text(encoding="utf-8")
            self.assertIn("Traceback", stderr_log)
            self.assertIn("RuntimeError: BOOM_TRACEBACK", stderr_log)

    def test_autostart_render_matches_install_windows_cross_render_and_relative_state_dir(
        self,
    ) -> None:
        # 1. Mocked win32 host with sibling pythonw.exe: render and install --dry-run match /TR
        with tempfile.TemporaryDirectory() as td:
            py_dir = Path(td) / "py"
            py_dir.mkdir()
            fake_python = py_dir / "python.exe"
            fake_pythonw = py_dir / "pythonw.exe"
            fake_python.write_text("", encoding="utf-8")
            fake_pythonw.write_text("", encoding="utf-8")
            repo_dir = Path(td) / "repo"
            state_dir = Path(td) / "state"

            with (
                mock.patch("timbre.autostart.sys.platform", "win32"),
                mock.patch("timbre.autostart.sys.executable", str(fake_python)),
                mock.patch("timbre.cli.sys.platform", "win32"),
            ):
                buf_render = io.StringIO()
                rc_render = main(
                    [
                        "autostart",
                        "render",
                        "--platform",
                        "win32",
                        "--repo-dir",
                        str(repo_dir),
                        "--state-dir",
                        str(state_dir),
                        "--json",
                    ],
                    stdout=buf_render,
                )
                buf_install = io.StringIO()
                rc_install = main(
                    [
                        "autostart",
                        "install",
                        "--dry-run",
                        "--platform",
                        "win32",
                        "--repo-dir",
                        str(repo_dir),
                        "--state-dir",
                        str(state_dir),
                        "--json",
                    ],
                    stdout=buf_install,
                )
            self.assertEqual(rc_render, EXIT_OK)
            self.assertEqual(rc_install, EXIT_OK)
            render_args = json.loads(buf_render.getvalue())["args"]
            install_args = json.loads(buf_install.getvalue())["commands"][0]
            render_tr = render_args[render_args.index("/TR") + 1]
            install_tr = install_args[install_args.index("/TR") + 1]
            self.assertEqual(render_tr, install_tr)
            self.assertTrue(render_tr.startswith(f'"{fake_pythonw}"'))

        # 2. Cross-OS render on macOS for win32 keeps Windows paths without macOS CWD prefix
        with mock.patch("timbre.cli.sys.platform", "darwin"), mock.patch(
            "timbre.autostart.sys.platform", "darwin"
        ):
            buf_cross = io.StringIO()
            rc_cross = main(
                [
                    "autostart",
                    "render",
                    "--platform",
                    "win32",
                    "--repo-dir",
                    r"C:\Users\gon\dev\goncloud-timbre",
                    "--state-dir",
                    r"C:\Users\gon\AppData\Local\timbre",
                    "--json",
                ],
                stdout=buf_cross,
            )
            self.assertEqual(rc_cross, EXIT_OK)
            cross_args = json.loads(buf_cross.getvalue())["args"]
            cross_tr = cross_args[cross_args.index("/TR") + 1]
            self.assertTrue(
                cross_tr.startswith(
                    '"pyw.exe" "C:\\Users\\gon\\dev\\goncloud-timbre\\run_tick.py"'
                ),
                msg=f"unexpected cross_tr={cross_tr!r}",
            )
            self.assertIn(r'--state-dir "C:\Users\gon\AppData\Local\timbre"', cross_tr)

            # 3. Same-OS render on macOS with relative --state-dir resolves absolute paths in plist
            buf_rel = io.StringIO()
            rc_rel = main(
                [
                    "autostart",
                    "render",
                    "--platform",
                    "darwin",
                    "--state-dir",
                    "rel/state",
                ],
                stdout=buf_rel,
            )
            self.assertEqual(rc_rel, EXIT_OK)
            parsed = plistlib.loads(buf_rel.getvalue().encode("utf-8"))
            expected_abs = str(Path("rel/state").resolve())
            self.assertTrue(Path(expected_abs).is_absolute())
            prog_args = parsed["ProgramArguments"]
            self.assertEqual(prog_args[prog_args.index("--state-dir") + 1], expected_abs)
            self.assertEqual(
                parsed["StandardOutPath"],
                str(Path(expected_abs) / "launchd.stdout.log"),
            )

    def test_cli_handles_ascii_and_cp1252_stdout_without_unicode_encode_error(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent

        env_ascii = dict(os.environ)
        env_ascii["PYTHONIOENCODING"] = "ascii"
        env_ascii["PYTHONUTF8"] = "0"
        res_ascii = subprocess.run(
            [sys.executable, "-m", "timbre", "rules", "show"],
            cwd=str(repo_root),
            env=env_ascii,
            capture_output=True,
            check=False,
        )
        self.assertEqual(res_ascii.returncode, 0, msg=res_ascii.stderr.decode("utf-8", "replace"))

        with tempfile.TemporaryDirectory() as td:
            rules_dir = Path(td)
            (rules_dir / "orchestrator.md").write_text(
                "Regla: 🚀 ✅ verificar PR\n", encoding="utf-8"
            )
            (rules_dir / "worker.md").write_text("Regla worker: acción\n", encoding="utf-8")

            env_cp1252 = dict(os.environ)
            env_cp1252["PYTHONIOENCODING"] = "cp1252"
            env_cp1252["PYTHONUTF8"] = "0"
            res_cp1252 = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "timbre",
                    "rules",
                    "show",
                    "--rules-dir",
                    td,
                    "--json",
                ],
                cwd=str(repo_root),
                env=env_cp1252,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                res_cp1252.returncode, 0, msg=res_cp1252.stderr.decode("utf-8", "replace")
            )
            parsed = json.loads(res_cp1252.stdout.decode("utf-8"))
            self.assertEqual(parsed["orchestrator_rules"], "Regla: 🚀 ✅ verificar PR")

            # Also verify non-reconfigurable narrow-encoding stream emits valid JSON for non-BMP emojis
            class _StrictCp1252Stream:
                encoding = "cp1252"

                def __init__(self) -> None:
                    self.chunks: list[str] = []

                def write(self, text: str) -> int:
                    text.encode("cp1252")  # raises UnicodeEncodeError on 🚀 and ✅
                    self.chunks.append(text)
                    return len(text)

                def flush(self) -> None:
                    pass

            strict_stream = _StrictCp1252Stream()
            rc_strict = main(
                ["rules", "show", "--rules-dir", td, "--json"],
                stdout=strict_stream,  # type: ignore[arg-type]
            )
            self.assertEqual(rc_strict, EXIT_OK)
            strict_parsed = json.loads("".join(strict_stream.chunks))
            self.assertEqual(strict_parsed["orchestrator_rules"], "Regla: 🚀 ✅ verificar PR")

    def test_david_telegram_alerts_use_plain_spanish_and_friendly_machine_names(self) -> None:
        from timbre.decide import _format_david_hecho_message, _friendly_machine_name
        from timbre.models import Hecho

        self.assertEqual(_friendly_machine_name("Mac.lan"), "MacBook Pro")
        self.assertEqual(_friendly_machine_name("Gons-Mac-Mini-2.local"), "Mac Mini")
        self.assertEqual(_friendly_machine_name("Gon-PC"), "Gon-PC")

        f4 = Hecho(
            kind="F4_orch_terminated",
            project_id="goncloud-orbit",
            target="david",
            orchestrator_id="orch-1",
            fact_key="f4:goncloud-orbit:orch-1:2026-11-22T10:00:00Z",
            detected_at=_utc(2026, 11, 22, 10, 0, 0),
            summary="orchestrator orch-1 terminated with pending work in goncloud-orbit",
        )
        msg_f4 = _format_david_hecho_message(f4, "Mac.lan")
        self.assertIn("MacBook Pro", msg_f4)
        self.assertIn("Se cerró el coordinador", msg_f4)
        self.assertNotIn("F4_orch_terminated", msg_f4)

        f5 = Hecho(
            kind="F5_stalled_2h",
            project_id="orbit-temporada-01",
            target="david",
            orchestrator_id="orch-1",
            fact_key="f5:orbit-temporada-01:2026-11-22T08:00:00Z",
            detected_at=_utc(2026, 11, 22, 10, 0, 0),
            summary="project orbit-temporada-01 stalled for 7200s with pending work",
        )
        msg_f5 = _format_david_hecho_message(f5, "Gons-Mac-Mini-2.local")
        self.assertIn("Mac Mini", msg_f5)
        self.assertIn("más de 2 horas sin avance", msg_f5)
        self.assertNotIn("F5_stalled_2h", msg_f5)


if __name__ == "__main__":
    unittest.main()
