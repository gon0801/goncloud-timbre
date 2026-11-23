"""Behavior-focused tests for versioned rules, managed-block merging, AO sync, and CLI."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest

from timbre.cli import (
    EXIT_CLI_CONTRACT_ERROR,
    EXIT_DAEMON_OFFLINE,
    EXIT_OK,
    EXIT_RULES_OUT_OF_SYNC,
    main,
)
from timbre.lector import CmdResult
from timbre.models import CliContractError, DaemonOffline
from timbre.rules import (
    BLOCK_BEGIN,
    BLOCK_END,
    RulesCheckResult,
    RulesSyncResult,
    check_project_rules,
    default_rules_dir,
    load_rules_bundle,
    merge_managed_block,
    sync_project_rules,
)


def _ok(payload: object) -> CmdResult:
    return CmdResult(returncode=0, stdout=json.dumps(payload), stderr="")


def _ao_status_ready() -> dict[str, object]:
    return {"state": "ready", "pid": 1234, "port": 3001, "health": "ok"}


def _ao_version_ok() -> CmdResult:
    return CmdResult(
        returncode=0,
        stdout="ao version 0.15.3 commit dec37bc9941e built 2026-11-16T15:58:11Z\n",
        stderr="",
    )


class FakeProjectRunner:
    """Stateful fake AO CommandRunner that tracks project rules across check/sync calls."""

    def __init__(
        self,
        *,
        project_id: str = "prueba-sandbox",
        orchestrator_rules: str | None = None,
        agent_rules: str | None = None,
        status_result: CmdResult | None = None,
        get_result: CmdResult | None = None,
        set_result: CmdResult | None = None,
    ) -> None:
        self.project_id = project_id
        self.orchestrator_rules = orchestrator_rules
        self.agent_rules = agent_rules
        self.status_result = status_result
        self.get_result = get_result
        self.set_result = set_result
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, cmd: list[str], timeout: float) -> CmdResult:
        self.calls.append(tuple(cmd))
        if cmd[1:] == ["status", "--json"]:
            return self.status_result if self.status_result is not None else _ok(_ao_status_ready())
        if cmd[1:] == ["--version"]:
            return _ao_version_ok()
        if cmd[1:] == ["project", "get", self.project_id, "--json"]:
            if self.get_result is not None:
                return self.get_result
            config: dict[str, object] = {
                "worker": {"agent": "opencode-v2"},
                "orchestrator": {"agentConfig": {}},
            }
            if self.orchestrator_rules is not None:
                config["orchestratorRules"] = self.orchestrator_rules
            if self.agent_rules is not None:
                config["agentRules"] = self.agent_rules
            return _ok(
                {
                    "status": "ok",
                    "project": {
                        "id": self.project_id,
                        "name": "Sandbox",
                        "config": config,
                    },
                }
            )
        if len(cmd) >= 4 and cmd[1:4] == ["project", "set-config", self.project_id]:
            if self.set_result is not None:
                return self.set_result
            idx = 4
            while idx < len(cmd):
                flag = cmd[idx]
                if flag == "--orchestrator-rules":
                    self.orchestrator_rules = cmd[idx + 1]
                    idx += 2
                elif flag == "--agent-rules":
                    self.agent_rules = cmd[idx + 1]
                    idx += 2
                elif flag == "--json":
                    idx += 1
                else:
                    raise AssertionError(f"Unexpected set-config flag: {flag!r} in {cmd!r}")
            return _ok({"status": "ok", "project": {"id": self.project_id}})
        raise AssertionError(f"Unexpected command invoked: {cmd!r}")


class TestMergeManagedBlock(unittest.TestCase):
    def test_empty_existing_returns_wrapped_block_and_is_idempotent(self) -> None:
        merged = merge_managed_block("", "Regla 1\nRegla 2\n")
        self.assertEqual(merged, f"{BLOCK_BEGIN}\nRegla 1\nRegla 2\n{BLOCK_END}")
        self.assertEqual(merge_managed_block("   \n\n  ", "Regla 1\nRegla 2"), merged)
        self.assertEqual(merge_managed_block(merged, "Regla 1\nRegla 2"), merged)

    def test_preserves_existing_project_instructions_and_is_idempotent(self) -> None:
        project_notes = "# Proyecto Orbit\nUsa Python 3.12 y nunca toques prod."
        once = merge_managed_block(project_notes, "Bloque v1")
        self.assertTrue(once.startswith(project_notes + "\n\n" + BLOCK_BEGIN))
        self.assertTrue(once.endswith(BLOCK_END))

        twice = merge_managed_block(once, "Bloque v1")
        self.assertEqual(twice, once)

    def test_updates_only_managed_region_preserving_prefix_and_suffix_verbatim(self) -> None:
        prefix = "Instruccion previa especifica.\n\n"
        suffix = "\n\nNota final del proyecto."
        existing = f"{prefix}{BLOCK_BEGIN}\nVersion vieja\n{BLOCK_END}{suffix}"

        updated = merge_managed_block(existing, "Version nueva\nLinea 2")
        self.assertEqual(
            updated,
            f"{prefix}{BLOCK_BEGIN}\nVersion nueva\nLinea 2\n{BLOCK_END}{suffix}",
        )
        self.assertEqual(merge_managed_block(updated, "Version nueva\nLinea 2"), updated)

    def test_replace_all_discards_existing_project_text(self) -> None:
        existing = "Texto previo que se reemplaza."
        replaced = merge_managed_block(existing, "Solo Timbre", replace_all=True)
        self.assertEqual(replaced, f"{BLOCK_BEGIN}\nSolo Timbre\n{BLOCK_END}")
        self.assertEqual(merge_managed_block(replaced, "Solo Timbre", replace_all=True), replaced)

    def test_merge_managed_block_rejects_malformed_markers_unless_replace_all(self) -> None:
        unclosed = f"{BLOCK_BEGIN}\nstale\nCRITICAL RULE"
        orphan_end = f"CRITICAL RULE\n{BLOCK_END}"
        reversed_markers = f"{BLOCK_END}\nfoo\n{BLOCK_BEGIN}"
        duplicated = (
            f"{BLOCK_BEGIN}\nfirst\n{BLOCK_END}\nmiddle\n{BLOCK_BEGIN}\nsecond\n{BLOCK_END}"
        )

        for label, bad_text in (
            ("unclosed_begin", unclosed),
            ("orphan_end", orphan_end),
            ("reversed_markers", reversed_markers),
            ("duplicated_markers", duplicated),
        ):
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    merge_managed_block(bad_text, "Reglas limpias")

        expected_clean = f"{BLOCK_BEGIN}\nReglas limpias\n{BLOCK_END}"
        self.assertEqual(
            merge_managed_block(unclosed, "Reglas limpias", replace_all=True),
            expected_clean,
        )
        self.assertEqual(
            merge_managed_block(reversed_markers, "Reglas limpias", replace_all=True),
            expected_clean,
        )
        self.assertEqual(
            merge_managed_block(duplicated, "Reglas limpias", replace_all=True),
            expected_clean,
        )

    def test_rules_reject_reserved_markers_in_managed_body_and_bundle(self) -> None:
        wrapped_body = f"{BLOCK_BEGIN}\nRegla copiada\n{BLOCK_END}"
        for replace_flag in (False, True):
            with self.subTest(case="wrapped_body", replace_all=replace_flag):
                with self.assertRaises(ValueError):
                    merge_managed_block("", wrapped_body, replace_all=replace_flag)
            with self.subTest(case="end_marker_only", replace_all=replace_flag):
                with self.assertRaises(ValueError):
                    merge_managed_block("existing", f"Regla\n{BLOCK_END}", replace_all=replace_flag)

        with tempfile.TemporaryDirectory() as tmpdir:
            custom_dir = Path(tmpdir)
            (custom_dir / "orchestrator.md").write_text(wrapped_body, encoding="utf-8")
            (custom_dir / "worker.md").write_text("Reglas worker limpias", encoding="utf-8")

            with self.assertRaises(ValueError):
                load_rules_bundle(custom_dir)

            runner = FakeProjectRunner(project_id="proj-bad-bundle")
            with self.assertRaises(ValueError):
                sync_project_rules(
                    "proj-bad-bundle",
                    rules_dir=custom_dir,
                    replace_all=True,
                    runner=runner,
                    ao_bin="/bin/ao",
                )
            self.assertFalse(any("set-config" in c for c in runner.calls))


class TestLoadRulesBundle(unittest.TestCase):
    def test_loads_real_versioned_rules_with_required_directives(self) -> None:
        bundle = load_rules_bundle()
        self.assertEqual(default_rules_dir().name, "rules")

        orch = bundle.orchestrator_rules
        worker = bundle.agent_rules

        # Orchestrator directives
        for token in (
            "[TIMBRE]",
            "F1_worker_idle",
            "ao session get",
            "git status",
            "F2_pr_approved",
            "headRefOid",
            "targetSha",
            "gh pr merge --merge --match-head-commit",
            "F2_ci_done",
            "ao review trigger",
            "F3_review_cancelled",
            "F3_review_stalled",
            "--rerun",
            "--needs-input",
            "--stuck",
            "ao spawn",
            "ao automation",
            "approved",
        ):
            self.assertIn(token, orch)

        # Worker directives
        for token in (
            "ao report --needs-input",
            "ao report --stuck",
            "ao spawn",
            "ao automation",
            "approved",
        ):
            self.assertIn(token, worker)

        # Formatting hygiene: no em/en dashes or curly quotes
        for text in (orch, worker):
            for forbidden in ("\u2014", "\u2013", "\u201c", "\u201d", "\u2018", "\u2019"):
                self.assertNotIn(forbidden, text)


class TestCheckAndSyncProjectRules(unittest.TestCase):
    def test_check_project_rules_out_of_sync_then_in_sync(self) -> None:
        bundle = load_rules_bundle()
        runner_empty = FakeProjectRunner(project_id="proj-a")
        res_out = check_project_rules("proj-a", runner=runner_empty, ao_bin="/bin/ao")
        self.assertIsInstance(res_out, RulesCheckResult)
        assert isinstance(res_out, RulesCheckResult)
        self.assertFalse(res_out.in_sync)
        self.assertFalse(res_out.orchestrator_in_sync)
        self.assertFalse(res_out.agent_in_sync)
        self.assertNotEqual(res_out.orchestrator_hash, res_out.expected_orchestrator_hash)
        self.assertNotEqual(res_out.agent_hash, res_out.expected_agent_hash)
        self.assertEqual(len(res_out.orchestrator_hash), 12)
        self.assertEqual(len(res_out.expected_agent_hash), 12)

        runner_synced = FakeProjectRunner(
            project_id="proj-a",
            orchestrator_rules=merge_managed_block("Custom orch.", bundle.orchestrator_rules),
            agent_rules=merge_managed_block("Custom worker.", bundle.agent_rules),
        )
        res_in = check_project_rules("proj-a", runner=runner_synced, ao_bin="/bin/ao")
        self.assertIsInstance(res_in, RulesCheckResult)
        assert isinstance(res_in, RulesCheckResult)
        self.assertTrue(res_in.in_sync)
        self.assertTrue(res_in.orchestrator_in_sync)
        self.assertTrue(res_in.agent_in_sync)
        self.assertEqual(res_in.orchestrator_hash, res_in.expected_orchestrator_hash)
        self.assertEqual(res_in.agent_hash, res_in.expected_agent_hash)

    def test_check_project_rules_returns_daemon_offline_and_contract_error(self) -> None:
        offline_runner = FakeProjectRunner(
            project_id="proj-a",
            status_result=CmdResult(returncode=1, stdout="", stderr="daemon is not running\n"),
        )
        offline = check_project_rules("proj-a", runner=offline_runner, ao_bin="/bin/ao")
        self.assertIsInstance(offline, DaemonOffline)

        malformed_runner = FakeProjectRunner(
            project_id="proj-a",
            get_result=_ok({"status": "ok"}),
        )
        contract_err = check_project_rules("proj-a", runner=malformed_runner, ao_bin="/bin/ao")
        self.assertIsInstance(contract_err, CliContractError)
        assert isinstance(contract_err, CliContractError)
        self.assertIn("project", contract_err.detail)

    def test_sync_preserves_existing_text_never_uses_forbidden_flags_and_is_noop_on_second_run(
        self,
    ) -> None:
        existing_orch = "# Reglas propias del proyecto\nRespeta el congelado de viernes."
        existing_agent = "# Reglas worker del proyecto\nCorre pytest antes de subir."
        runner = FakeProjectRunner(
            project_id="proj-safe",
            orchestrator_rules=existing_orch,
            agent_rules=existing_agent,
        )

        first = sync_project_rules("proj-safe", runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(first, RulesSyncResult)
        assert isinstance(first, RulesSyncResult)
        self.assertTrue(first.changed)
        self.assertFalse(first.dry_run)
        self.assertTrue(first.orchestrator_updated)
        self.assertTrue(first.agent_updated)
        self.assertIn("--orchestrator-rules", first.argv)
        self.assertIn("--agent-rules", first.argv)
        self.assertNotIn("--config-json", first.argv)
        self.assertNotIn("--clear", first.argv)

        # Existing project rules preserved verbatim alongside managed block
        assert runner.orchestrator_rules is not None
        assert runner.agent_rules is not None
        self.assertIn(existing_orch, runner.orchestrator_rules)
        self.assertIn(BLOCK_BEGIN, runner.orchestrator_rules)
        self.assertIn(BLOCK_END, runner.orchestrator_rules)
        self.assertIn(existing_agent, runner.agent_rules)
        self.assertIn(BLOCK_BEGIN, runner.agent_rules)
        self.assertIn(BLOCK_END, runner.agent_rules)

        # Second sync is a complete no-op with zero set-config calls
        calls_before_second = len(runner.calls)
        second = sync_project_rules("proj-safe", runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(second, RulesSyncResult)
        assert isinstance(second, RulesSyncResult)
        self.assertFalse(second.changed)
        self.assertFalse(second.orchestrator_updated)
        self.assertFalse(second.agent_updated)
        self.assertEqual(second.argv, ())
        new_calls = runner.calls[calls_before_second:]
        self.assertFalse(any("set-config" in c for c in new_calls))

    def test_sync_updates_only_the_drifted_field(self) -> None:
        bundle = load_rules_bundle()
        runner = FakeProjectRunner(
            project_id="proj-partial",
            orchestrator_rules=merge_managed_block("", bundle.orchestrator_rules),
            agent_rules="Solo reglas locales",
        )
        res = sync_project_rules("proj-partial", runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(res, RulesSyncResult)
        assert isinstance(res, RulesSyncResult)
        self.assertTrue(res.changed)
        self.assertFalse(res.orchestrator_updated)
        self.assertTrue(res.agent_updated)
        self.assertNotIn("--orchestrator-rules", res.argv)
        self.assertIn("--agent-rules", res.argv)

    def test_sync_dry_run_returns_exact_argv_without_calling_set_config(self) -> None:
        runner = FakeProjectRunner(project_id="proj-dry")
        res = sync_project_rules("proj-dry", dry_run=True, runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(res, RulesSyncResult)
        assert isinstance(res, RulesSyncResult)
        self.assertTrue(res.changed)
        self.assertTrue(res.dry_run)
        self.assertTrue(res.orchestrator_updated)
        self.assertTrue(res.agent_updated)
        self.assertEqual(res.argv[:4], ("/bin/ao", "project", "set-config", "proj-dry"))
        self.assertEqual(res.argv[-1], "--json")
        self.assertNotIn("--config-json", res.argv)
        self.assertNotIn("--clear", res.argv)
        self.assertFalse(any("set-config" in c for c in runner.calls))

    def test_rules_check_and_sync_treat_crlf_as_in_sync(self) -> None:
        bundle = load_rules_bundle()
        orch_crlf = merge_managed_block("Custom orch.", bundle.orchestrator_rules).replace(
            "\n", "\r\n"
        )
        agent_crlf = merge_managed_block("Custom worker.", bundle.agent_rules).replace(
            "\n", "\r\n"
        )
        runner = FakeProjectRunner(
            project_id="proj-win",
            orchestrator_rules=orch_crlf,
            agent_rules=agent_crlf,
        )

        checked = check_project_rules("proj-win", runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(checked, RulesCheckResult)
        assert isinstance(checked, RulesCheckResult)
        self.assertTrue(checked.in_sync)
        self.assertTrue(checked.orchestrator_in_sync)
        self.assertTrue(checked.agent_in_sync)
        self.assertEqual(checked.orchestrator_hash, checked.expected_orchestrator_hash)
        self.assertEqual(checked.agent_hash, checked.expected_agent_hash)

        synced = sync_project_rules("proj-win", runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(synced, RulesSyncResult)
        assert isinstance(synced, RulesSyncResult)
        self.assertFalse(synced.changed)
        self.assertFalse(any("set-config" in c for c in runner.calls))

    def test_rules_status_contract_drift_returns_cli_contract_error(self) -> None:
        drift_runner = FakeProjectRunner(
            project_id="proj-drift",
            status_result=CmdResult(
                returncode=1, stdout="", stderr="Error: unknown flag: --json\n"
            ),
        )
        checked = check_project_rules("proj-drift", runner=drift_runner, ao_bin="/bin/ao")
        self.assertIsInstance(checked, CliContractError)
        assert isinstance(checked, CliContractError)
        self.assertEqual(checked.command, "ao status --json")

        synced = sync_project_rules("proj-drift", runner=drift_runner, ao_bin="/bin/ao")
        self.assertIsInstance(synced, CliContractError)
        assert isinstance(synced, CliContractError)
        self.assertEqual(synced.command, "ao status --json")

        timeout_runner = FakeProjectRunner(
            project_id="proj-timeout",
            status_result=CmdResult(
                returncode=124,
                stdout="",
                stderr="command timed out after 10s: /bin/ao status --json",
            ),
        )
        self.assertIsInstance(
            check_project_rules("proj-timeout", runner=timeout_runner, ao_bin="/bin/ao"),
            DaemonOffline,
        )
        self.assertIsInstance(
            sync_project_rules("proj-timeout", runner=timeout_runner, ao_bin="/bin/ao"),
            DaemonOffline,
        )


class TestRulesCli(unittest.TestCase):
    def test_cli_rules_show_human_and_json(self) -> None:
        out_json = io.StringIO()
        rc = main(["rules", "show", "--json"], stdout=out_json)
        self.assertEqual(rc, EXIT_OK)
        payload = json.loads(out_json.getvalue())
        self.assertIn("F1_worker_idle", payload["orchestrator_rules"])
        self.assertIn("ao report --needs-input", payload["agent_rules"])

        out_human = io.StringIO()
        rc_human = main(["rules", "show"], stdout=out_human)
        self.assertEqual(rc_human, EXIT_OK)
        self.assertIn("ORCHESTRATOR", out_human.getvalue())
        self.assertIn("WORKER", out_human.getvalue())

    def test_cli_rules_check_returns_4_when_out_of_sync_and_0_when_in_sync(self) -> None:
        runner = FakeProjectRunner(project_id="proj-cli")

        out_before = io.StringIO()
        rc_before = main(
            ["rules", "check", "proj-cli", "--json"],
            runner=runner,
            ao_bin="/bin/ao",
            stdout=out_before,
        )
        self.assertEqual(rc_before, EXIT_RULES_OUT_OF_SYNC)
        data_before = json.loads(out_before.getvalue())
        self.assertFalse(data_before["in_sync"])

        # Dry-run sync keeps rc=0 and does not mutate runner
        out_dry = io.StringIO()
        rc_dry = main(
            ["rules", "sync", "proj-cli", "--dry-run", "--json"],
            runner=runner,
            ao_bin="/bin/ao",
            stdout=out_dry,
        )
        self.assertEqual(rc_dry, EXIT_OK)
        data_dry = json.loads(out_dry.getvalue())
        self.assertTrue(data_dry["changed"])
        self.assertTrue(data_dry["dry_run"])
        self.assertFalse(any("set-config" in c for c in runner.calls))

        # Real sync against fake runner mutates state
        out_sync = io.StringIO()
        rc_sync = main(
            ["rules", "sync", "proj-cli", "--json"],
            runner=runner,
            ao_bin="/bin/ao",
            stdout=out_sync,
        )
        self.assertEqual(rc_sync, EXIT_OK)
        data_sync = json.loads(out_sync.getvalue())
        self.assertTrue(data_sync["changed"])
        self.assertFalse(data_sync["dry_run"])

        # Now check returns EXIT_OK (0)
        out_after = io.StringIO()
        rc_after = main(
            ["rules", "check", "proj-cli", "--json"],
            runner=runner,
            ao_bin="/bin/ao",
            stdout=out_after,
        )
        self.assertEqual(rc_after, EXIT_OK)
        data_after = json.loads(out_after.getvalue())
        self.assertTrue(data_after["in_sync"])

    def test_cli_rules_check_propagates_offline_and_contract_error_and_custom_rules_dir(
        self,
    ) -> None:
        offline_runner = FakeProjectRunner(
            project_id="proj-off",
            status_result=CmdResult(returncode=1, stdout="", stderr="connection refused\n"),
        )
        out_off = io.StringIO()
        rc_off = main(
            ["rules", "check", "proj-off", "--json"],
            runner=offline_runner,
            ao_bin="/bin/ao",
            stdout=out_off,
        )
        self.assertEqual(rc_off, EXIT_DAEMON_OFFLINE)

        bad_runner = FakeProjectRunner(
            project_id="proj-bad",
            get_result=_ok({"status": "ok", "project": "not-an-object"}),
        )
        out_bad = io.StringIO()
        rc_bad = main(
            ["rules", "sync", "proj-bad", "--json"],
            runner=bad_runner,
            ao_bin="/bin/ao",
            stdout=out_bad,
        )
        self.assertEqual(rc_bad, EXIT_CLI_CONTRACT_ERROR)

        with tempfile.TemporaryDirectory() as tmpdir:
            custom_dir = Path(tmpdir)
            (custom_dir / "orchestrator.md").write_text("Custom orch body", encoding="utf-8")
            (custom_dir / "worker.md").write_text("Custom worker body", encoding="utf-8")
            out_show = io.StringIO()
            rc_show = main(
                ["rules", "show", "--rules-dir", str(custom_dir), "--json"],
                stdout=out_show,
            )
            self.assertEqual(rc_show, EXIT_OK)
            payload = json.loads(out_show.getvalue())
            self.assertEqual(payload["orchestrator_rules"], "Custom orch body")
            self.assertEqual(payload["agent_rules"], "Custom worker body")


if __name__ == "__main__":
    unittest.main()
