"""Behavior-focused tests for versioned rules, managed-block merging, AO sync, and CLI."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from timbre.cli import (
    EXIT_CLI_CONTRACT_ERROR,
    EXIT_DAEMON_OFFLINE,
    EXIT_OK,
    EXIT_RULES_OUT_OF_SYNC,
    main,
)
from timbre.guard import CmdResult
from timbre.models import (
    CliContractError,
    DaemonOffline,
)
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

from support.ao_world import AoWorld, WorldProject


def _ok(payload: object) -> CmdResult:
    return CmdResult(returncode=0, stdout=json.dumps(payload), stderr="")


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

            runner = AoWorld(project_id="proj-bad-bundle")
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
            "F10_worker_dead",
            "sin respuesta",
            "reporte propio",
            "responde al",
            "--rerun",
            "--needs-input",
            "--stuck",
            "ao spawn",
            "ao automation",
            "approved",
            "## Despliegues",
            "Sin esperas por tiempo",
            "Nunca le pidas a David que corra algo a mano",
            "ssh pc",
            "## Cierre de encargo y limpieza",
            "ao session kill",
            "ao session cleanup",
            "CIERRE_ENCARGO:",
            "REAPERTURA_ENCARGO:",
            "No cierres tu propia sesión de coordinador",
        ):
            self.assertIn(token, orch)

        # Worker directives
        for token in (
            "ao report --needs-input",
            "ao report --stuck",
            "ao spawn",
            "ao automation",
            "approved",
            "## Temporales y borrados",
            ".tmp-ao/",
            "Nunca uses `rm -rf` con una variable",
        ):
            self.assertIn(token, worker)

        # Formatting hygiene: no em/en dashes or curly quotes
        for text in (orch, worker):
            for forbidden in ("\u2014", "\u2013", "\u201c", "\u201d", "\u2018", "\u2019"):
                self.assertNotIn(forbidden, text)


class TestCheckAndSyncProjectRules(unittest.TestCase):
    def test_check_project_rules_out_of_sync_then_in_sync(self) -> None:
        bundle = load_rules_bundle()
        runner_empty = AoWorld(project_id="proj-a")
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

        runner_synced = AoWorld(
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
        offline_runner = AoWorld(
            project_id="proj-a",
            status_result=CmdResult(returncode=1, stdout="", stderr="daemon is not running\n"),
        )
        offline = check_project_rules("proj-a", runner=offline_runner, ao_bin="/bin/ao")
        self.assertIsInstance(offline, DaemonOffline)

        malformed_runner = AoWorld(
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
        runner = AoWorld(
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
        runner = AoWorld(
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
        runner = AoWorld(project_id="proj-dry")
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
        runner = AoWorld(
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
        drift_runner = AoWorld(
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

        timeout_runner = AoWorld(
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

    def test_a_set_config_timeout_is_offline_not_contract(self) -> None:
        # B3: the tick reads a timeout as AO being down; `rules sync` used to call the
        # same timeout a broken contract and exit 3.
        stderr = "command timed out after 10.0s: /bin/ao project set-config proj-slow --json"
        runner = AoWorld(
            project_id="proj-slow",
            set_result=CmdResult(returncode=124, stdout="", stderr=stderr),
        )
        self.assertEqual(
            sync_project_rules("proj-slow", runner=runner, ao_bin="/bin/ao"),
            DaemonOffline(reason=stderr),
        )

        out = io.StringIO()
        rc = main(
            ["rules", "sync", "proj-slow", "--json"],
            runner=runner,
            ao_bin="/bin/ao",
            stdout=out,
        )
        self.assertEqual(rc, EXIT_DAEMON_OFFLINE)
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(out.getvalue()), {"status": "daemon_offline", "reason": stderr})
        self.assertIsNone(runner.orchestrator_rules)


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
        runner = AoWorld(project_id="proj-cli")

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
        offline_runner = AoWorld(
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

        bad_runner = AoWorld(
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

def _ao_session(
    session_id: str,
    project_id: str,
    *,
    role: str = "orchestrator",
    is_terminated: bool = False,
) -> dict[str, object]:
    return {
        "id": session_id,
        "projectId": project_id,
        "role": role,
        "status": "working",
        "activity": "idle",
        "isTerminated": is_terminated,
        "lastActivityAt": "2026-11-26T20:00:00Z",
        "updatedAt": "2026-11-26T20:00:00Z",
        "prs": [],
    }


class TestLiveCoordinatorsHearNewRules(unittest.TestCase):
    def _runner(self, **kwargs: object) -> AoWorld:
        return AoWorld(
            project_id="orbit",
            sessions=[
                _ao_session("orbit-39", "orbit"),
                _ao_session("orbit-12", "orbit", is_terminated=True),
                _ao_session("orbit-40", "orbit", role="worker"),
                _ao_session("otro-3", "otro"),
            ],
            **kwargs,  # type: ignore[arg-type]
        )

    def _synced_runner(self, **kwargs: object) -> AoWorld:
        bundle = load_rules_bundle()
        return self._runner(
            orchestrator_rules=merge_managed_block("", bundle.orchestrator_rules),
            agent_rules=merge_managed_block("", bundle.agent_rules),
            **kwargs,
        )

    def _message(self, send: tuple[str, ...]) -> str:
        return send[send.index("--message") + 1]

    def test_new_coordinator_rules_reach_each_live_coordinator_through_a_file(self) -> None:
        runner = self._runner()
        with tempfile.TemporaryDirectory() as tmpdir:
            res = sync_project_rules(
                "orbit", runner=runner, ao_bin="/bin/ao", state_dir=Path(tmpdir)
            )
            assert isinstance(res, RulesSyncResult)
            rules_file = Path(tmpdir).resolve() / "reglas" / "orbit-coordinador.md"
            self.assertEqual(
                rules_file.read_text(encoding="utf-8").strip(),
                load_rules_bundle().orchestrator_rules,
            )

        self.assertTrue(res.orchestrator_updated)
        self.assertEqual(res.rules_path, str(rules_file))
        self.assertEqual(res.notified_sessions, ("orbit-39",))
        self.assertEqual(res.notify_errors, ())
        self.assertEqual([send[3] for send in runner.sends], ["orbit-39"])
        message = self._message(runner.sends[0])
        self.assertTrue(message.startswith("[TIMBRE] Reglas del coordinador actualizadas"))
        self.assertIn(str(rules_file), message)
        self.assertIn("reemplazan las reglas Timbre que recibiste al arrancar", message)

    def test_rules_already_in_sync_wake_nobody(self) -> None:
        runner = self._synced_runner()
        with tempfile.TemporaryDirectory() as tmpdir:
            res = sync_project_rules(
                "orbit", runner=runner, ao_bin="/bin/ao", state_dir=Path(tmpdir)
            )
            self.assertFalse((Path(tmpdir) / "reglas").exists())
        assert isinstance(res, RulesSyncResult)
        self.assertFalse(res.changed)
        self.assertEqual(runner.sends, [])
        self.assertIsNone(res.rules_path)

    def test_only_worker_rules_changing_wakes_no_coordinator(self) -> None:
        bundle = load_rules_bundle()
        runner = self._runner(
            orchestrator_rules=merge_managed_block("", bundle.orchestrator_rules),
            agent_rules="Solo reglas locales",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            res = sync_project_rules(
                "orbit", runner=runner, ao_bin="/bin/ao", state_dir=Path(tmpdir)
            )
        assert isinstance(res, RulesSyncResult)
        self.assertTrue(res.agent_updated)
        self.assertEqual(runner.sends, [])

    def test_notify_live_reaches_coordinators_even_when_ao_was_in_sync(self) -> None:
        runner = self._synced_runner()
        with tempfile.TemporaryDirectory() as tmpdir:
            res = sync_project_rules(
                "orbit",
                runner=runner,
                ao_bin="/bin/ao",
                state_dir=Path(tmpdir),
                notify_live=True,
            )
            self.assertTrue((Path(tmpdir) / "reglas" / "orbit-coordinador.md").is_file())
        assert isinstance(res, RulesSyncResult)
        self.assertFalse(res.changed)
        self.assertFalse(any("set-config" in call for call in runner.calls))
        self.assertEqual(res.notified_sessions, ("orbit-39",))

    def test_dry_run_tells_nobody(self) -> None:
        runner = self._runner()
        with tempfile.TemporaryDirectory() as tmpdir:
            sync_project_rules(
                "orbit",
                runner=runner,
                ao_bin="/bin/ao",
                state_dir=Path(tmpdir),
                dry_run=True,
                notify_live=True,
            )
            self.assertFalse((Path(tmpdir) / "reglas").exists())
        self.assertEqual(runner.sends, [])

    def test_a_failed_notice_keeps_the_sync_and_is_reported(self) -> None:
        runner = self._runner(
            send_result=CmdResult(returncode=1, stdout="", stderr="session busy\n"),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            res = sync_project_rules(
                "orbit", runner=runner, ao_bin="/bin/ao", state_dir=Path(tmpdir)
            )
        assert isinstance(res, RulesSyncResult)
        self.assertTrue(res.changed)
        assert runner.orchestrator_rules is not None
        self.assertIn(BLOCK_BEGIN, runner.orchestrator_rules)
        self.assertEqual(res.notified_sessions, ())
        self.assertEqual(res.notify_errors, ("orbit-39: session busy",))

        listing_fails = self._runner(
            session_ls_result=CmdResult(returncode=1, stdout="", stderr="boom\n"),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            res_ls = sync_project_rules(
                "orbit", runner=listing_fails, ao_bin="/bin/ao", state_dir=Path(tmpdir)
            )
        assert isinstance(res_ls, RulesSyncResult)
        self.assertTrue(res_ls.changed)
        self.assertEqual(res_ls.notify_errors, ("ao session ls: boom",))

    def test_cli_reports_who_was_told_and_what_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out_json = io.StringIO()
            rc = main(
                ["rules", "sync", "orbit", "--notify-live", "--state-dir", tmpdir, "--json"],
                runner=self._synced_runner(),
                ao_bin="/bin/ao",
                stdout=out_json,
            )
            self.assertEqual(rc, EXIT_OK)
            payload = json.loads(out_json.getvalue())
            self.assertEqual(payload["notified_sessions"], ["orbit-39"])
            self.assertEqual(payload["notify_errors"], [])
            self.assertTrue(payload["rules_path"].endswith("orbit-coordinador.md"))

            out_human = io.StringIO()
            rc_human = main(
                ["rules", "sync", "orbit", "--state-dir", tmpdir],
                runner=self._runner(
                    send_result=CmdResult(returncode=1, stdout="", stderr="session busy\n")
                ),
                ao_bin="/bin/ao",
                stdout=out_human,
            )
            self.assertEqual(rc_human, EXIT_OK)
            self.assertIn("notify_error=orbit-39: session busy", out_human.getvalue())
            self.assertIn("rules_path=", out_human.getvalue())

    def test_a_failed_rules_write_keeps_the_previous_file_and_tells_nobody(self) -> None:
        runner = self._runner()
        with tempfile.TemporaryDirectory() as tmpdir:
            rules_file = Path(tmpdir).resolve() / "reglas" / "orbit-coordinador.md"
            rules_file.parent.mkdir(parents=True)
            rules_file.write_text("reglas previas\n", encoding="utf-8")
            with mock.patch("os.replace", side_effect=OSError("disco lleno")):
                res = sync_project_rules(
                    "orbit", runner=runner, ao_bin="/bin/ao", state_dir=Path(tmpdir)
                )
            self.assertEqual(rules_file.read_text(encoding="utf-8"), "reglas previas\n")
            self.assertEqual(list(rules_file.parent.iterdir()), [rules_file])
        assert isinstance(res, RulesSyncResult)
        self.assertEqual(runner.sends, [])
        self.assertEqual(len(res.notify_errors), 1)
        self.assertIn("disco lleno", res.notify_errors[0])

    def test_a_failed_epoch_write_names_the_epoch_file(self) -> None:
        runner = self._runner()
        with tempfile.TemporaryDirectory() as tmpdir:
            reglas = Path(tmpdir).resolve() / "reglas"
            epoch_file = reglas / "orbit-coordinador.json"
            epoch_file.mkdir(parents=True)
            res = sync_project_rules(
                "orbit", runner=runner, ao_bin="/bin/ao", state_dir=Path(tmpdir)
            )
            self.assertFalse((reglas / "orbit-coordinador.md").exists())
        assert isinstance(res, RulesSyncResult)
        self.assertEqual(runner.sends, [])
        self.assertEqual(len(res.notify_errors), 1)
        self.assertTrue(
            res.notify_errors[0].startswith(f"{epoch_file}: "), res.notify_errors
        )

    def test_a_malformed_session_is_reported_instead_of_dropped(self) -> None:
        runner = self._runner()
        runner.sessions.append({"id": "orbit-77", "projectId": "orbit"})
        with tempfile.TemporaryDirectory() as tmpdir:
            res = sync_project_rules(
                "orbit", runner=runner, ao_bin="/bin/ao", state_dir=Path(tmpdir)
            )
        assert isinstance(res, RulesSyncResult)
        self.assertEqual(res.notified_sessions, ("orbit-39",))
        self.assertEqual(len(res.notify_errors), 1)
        self.assertTrue(res.notify_errors[0].startswith("ao session ls: "), res.notify_errors)
        self.assertIn("role", res.notify_errors[0])


class DedupingAo(AoWorld):
    """AO drops a second message with the same (session, client_message_id)."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.delivered: list[tuple[str, str]] = []

    def __call__(self, cmd: list[str], timeout: float) -> CmdResult:
        res = super().__call__(cmd, timeout)
        if cmd[1] == "send" and res.returncode == 0:
            key = (cmd[cmd.index("--session") + 1], cmd[cmd.index("--client-message-id") + 1])
            if key not in self.delivered:
                self.delivered.append(key)
        return res


class TestEveryRulesChangeReachesTheCoordinator(unittest.TestCase):
    def _rules_dir(self, root: Path, name: str) -> Path:
        base = root / name
        base.mkdir()
        (base / "orchestrator.md").write_text(f"Reglas del coordinador {name}\n", encoding="utf-8")
        (base / "worker.md").write_text("Reglas del trabajador\n", encoding="utf-8")
        return base

    def _sync(self, ao: DedupingAo, rules_dir: Path, state_dir: Path, **kwargs: object) -> RulesSyncResult:
        res = sync_project_rules(
            "orbit",
            rules_dir=rules_dir,
            runner=ao,
            ao_bin="/bin/ao",
            state_dir=state_dir,
            **kwargs,  # type: ignore[arg-type]
        )
        assert isinstance(res, RulesSyncResult)
        return res

    def test_a_rollback_is_a_new_notice_and_a_retry_is_not(self) -> None:
        ao = DedupingAo(project_id="orbit", sessions=[_ao_session("orbit-39", "orbit")])
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            rules_a = self._rules_dir(root, "A")
            rules_b = self._rules_dir(root, "B")
            state_dir = root / "estado"

            self._sync(ao, rules_a, state_dir)
            self._sync(ao, rules_b, state_dir)
            self._sync(ao, rules_a, state_dir)
            self.assertEqual(len(ao.delivered), 3)

            self._sync(ao, rules_a, state_dir, notify_live=True)
            self.assertEqual(len(ao.delivered), 3)
            self.assertEqual(len(ao.sends), 4)

    def test_a_transition_whose_notice_failed_is_delivered_once_on_retry(self) -> None:
        ao = DedupingAo(project_id="orbit", sessions=[_ao_session("orbit-39", "orbit")])
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            rules_a = self._rules_dir(root, "A")
            rules_b = self._rules_dir(root, "B")
            state_dir = root / "estado"

            self._sync(ao, rules_a, state_dir)
            ao.send_result = CmdResult(returncode=1, stdout="", stderr="session busy\n")
            failed = self._sync(ao, rules_b, state_dir)
            self.assertEqual(failed.notify_errors, ("orbit-39: session busy",))
            self.assertEqual(len(ao.delivered), 1)

            ao.send_result = None
            self._sync(ao, rules_b, state_dir, notify_live=True)
            self._sync(ao, rules_b, state_dir, notify_live=True)
            self.assertEqual(len(ao.delivered), 2)

    def test_sync_updates_closure_rules_preserving_manual_prefix_verbatim(self) -> None:
        manual_prefix = (
            "# Reglas manuales del proyecto\n"
            "Conserva este prefijo manual intacto antes del bloque administrado.\n"
        )
        old_managed = (
            "<!-- TIMBRE-RULES:BEGIN -->\n"
            "# Reglas viejas\n"
            "<!-- TIMBRE-RULES:END -->"
        )
        runner = AoWorld(
            project_id="proj-caso",
            orchestrator_rules=f"{manual_prefix}\n{old_managed}\n",
            agent_rules="",
        )
        res = sync_project_rules("proj-caso", runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(res, RulesSyncResult)
        assert isinstance(res, RulesSyncResult)
        self.assertTrue(res.orchestrator_updated)
        self.assertTrue(runner.orchestrator_rules.startswith(manual_prefix))
        self.assertIn("## Cierre de encargo y limpieza", runner.orchestrator_rules)
        self.assertIn("CIERRE_ENCARGO:", runner.orchestrator_rules)
        self.assertNotIn("# Reglas viejas", runner.orchestrator_rules)
        checked = check_project_rules("proj-caso", runner=runner, ao_bin="/bin/ao")
        self.assertIsInstance(checked, RulesCheckResult)
        assert isinstance(checked, RulesCheckResult)
        self.assertTrue(checked.in_sync)

    def test_cli_rules_check_and_sync_all_projects(self) -> None:
        bundle = load_rules_bundle()
        world = AoWorld()
        world.projects["proj-synced"] = WorldProject(
            id="proj-synced",
            orchestrator_rules=merge_managed_block("", bundle.orchestrator_rules),
            agent_rules=merge_managed_block("", bundle.agent_rules),
        )
        world.projects["proj-new"] = WorldProject(
            id="proj-new",
            orchestrator_rules="",
            agent_rules="",
        )

        out_check = io.StringIO()
        rc_check = main(
            ["rules", "check", "--all", "--json"],
            runner=world,
            ao_bin="/bin/ao",
            stdout=out_check,
        )
        self.assertEqual(rc_check, EXIT_RULES_OUT_OF_SYNC)
        payload_check = json.loads(out_check.getvalue())
        self.assertFalse(payload_check["in_sync"])
        by_id = {item["project_id"]: item for item in payload_check["projects"]}
        self.assertTrue(by_id["proj-synced"]["in_sync"])
        self.assertFalse(by_id["proj-new"]["in_sync"])

        out_sync = io.StringIO()
        rc_sync = main(
            ["rules", "sync", "--all", "--json"],
            runner=world,
            ao_bin="/bin/ao",
            stdout=out_sync,
        )
        self.assertEqual(rc_sync, EXIT_OK)
        payload_sync = json.loads(out_sync.getvalue())
        self.assertTrue(payload_sync["changed"])
        sync_by_id = {item["project_id"]: item for item in payload_sync["projects"]}
        self.assertFalse(sync_by_id["proj-synced"]["changed"])
        self.assertTrue(sync_by_id["proj-new"]["changed"])
        set_calls = [c for c in world.calls if "set-config" in c]
        self.assertEqual(len(set_calls), 1)
        self.assertEqual(set_calls[0][3], "proj-new")

        out_after = io.StringIO()
        rc_after = main(
            ["rules", "check", "--all", "--json"],
            runner=world,
            ao_bin="/bin/ao",
            stdout=out_after,
        )
        self.assertEqual(rc_after, EXIT_OK)
        self.assertTrue(json.loads(out_after.getvalue())["in_sync"])

        # Neither project_id nor --all (or both) fails cleanly
        with self.assertRaises(SystemExit) as missing_exc:
            main(["rules", "check"], runner=world, ao_bin="/bin/ao", stdout=io.StringIO())
        self.assertNotEqual(missing_exc.exception.code, 0)
        with self.assertRaises(SystemExit) as both_exc:
            main(
                ["rules", "sync", "proj-new", "--all"],
                runner=world,
                ao_bin="/bin/ao",
                stdout=io.StringIO(),
            )
        self.assertNotEqual(both_exc.exception.code, 0)

    def test_cli_rules_all_isolates_per_project_errors_and_keeps_syncing(self) -> None:
        world = AoWorld()
        world.projects["proj-bad"] = WorldProject(
            id="proj-bad",
            orchestrator_rules=f"{BLOCK_BEGIN}\nunclosed",
            agent_rules="",
        )
        world.projects["proj-ok"] = WorldProject(
            id="proj-ok",
            orchestrator_rules="",
            agent_rules="",
        )

        out_sync = io.StringIO()
        rc_sync = main(
            ["rules", "sync", "--all", "--json"],
            runner=world,
            ao_bin="/bin/ao",
            stdout=out_sync,
        )
        self.assertEqual(rc_sync, 1)
        data = json.loads(out_sync.getvalue())
        self.assertTrue(data["changed"])
        self.assertEqual([p["project_id"] for p in data["projects"]], ["proj-ok"])
        self.assertEqual(data["errors"][0]["project_id"], "proj-bad")
        self.assertEqual(data["errors"][0]["status"], "rules_error")

        # Invalid project list payload returns CLI contract error (exit 3)
        bad_world = AoWorld()
        bad_world.responses[("/bin/ao", "project", "ls", "--json")] = _ok({"projects": [{"id": "-bad"}]})
        out_bad = io.StringIO()
        rc_bad = main(
            ["rules", "check", "--all", "--json"],
            runner=bad_world,
            ao_bin="/bin/ao",
            stdout=out_bad,
        )
        self.assertEqual(rc_bad, EXIT_CLI_CONTRACT_ERROR)


if __name__ == "__main__":
    unittest.main()
