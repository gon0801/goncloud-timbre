"""Four real stops and the detect CLI over saved Fotos."""

from __future__ import annotations

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest

from timbre import (
    SCHEMA_VERSION,
    DetectorConfig,
    Foto,
    Hecho,
    PendingReport,
    ProjectInfo,
    PrSnapshot,
    ReviewSnapshot,
    SessionSnapshot,
    TurnSnapshot,
    detect,
    parse_utc_timestamp,
)
from timbre.cli import EXIT_CLI_CONTRACT_ERROR, EXIT_DAEMON_OFFLINE, EXIT_OK, main
from timbre.ledger import Baseline
from timbre.decide import fact_client_message_id, plan_notices as _plan_notices
from timbre.lector import CmdResult
from timbre.models import KINDS

import sys

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.detector_fixtures import *  # noqa: E402,F401,F403


class TestFourRealStops(unittest.TestCase):
    """Replay the 4 measured production stops from TEMPORADA 01."""

    def test_real_stop_1_2026_11_22_094221z_merged_worker_idle(self) -> None:
        # 01:42 PST = 09:42:21Z: orbit-temporada-01-11 (status=merged, activity=idle)
        # vs orchestrator orbit-temporada-01-8 last active at 07:32:40Z.
        worker_ts = _ts("2026-11-22T09:42:21Z")
        orch_ts = _ts("2026-11-22T07:32:40Z")
        project = ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit")

        def build_foto(captured_at: datetime, *, current_orch_ts: datetime = orch_ts) -> Foto:
            return _make_foto(
                captured_at,
                projects=(project,),
                sessions=(
                    _session(
                        "orbit-temporada-01-8",
                        "orbit-temporada-01",
                        role="orchestrator",
                        status="idle",
                        activity="idle",
                        last_activity_at=current_orch_ts,
                    ),
                    _session(
                        "orbit-temporada-01-11",
                        "orbit-temporada-01",
                        role="worker",
                        status="merged",
                        activity="idle",
                        last_activity_at=worker_ts,
                    ),
                ),
            )

        # At +119s -> 0 hechos
        hechos_119 = detect(build_foto(worker_ts + timedelta(seconds=119))).hechos
        self.assertEqual(hechos_119, ())

        # At +120s -> 1 F1_worker_idle
        hechos_120 = detect(build_foto(worker_ts + timedelta(seconds=120))).hechos
        self.assertEqual(len(hechos_120), 1)
        fact = hechos_120[0]
        self.assertEqual(fact.kind, "F1_worker_idle")
        self.assertEqual(fact.project_id, "orbit-temporada-01")
        self.assertEqual(fact.target, "orchestrator")
        self.assertEqual(fact.orchestrator_id, "orbit-temporada-01-8")
        self.assertEqual(
            fact.fact_key,
            "f1:orbit-temporada-01:orbit-temporada-01-11:2026-11-22T09:42:21Z",
        )
        self.assertEqual(
            fact.summary,
            "120s sin actividad. "
            "Lee el último reporte: ao session get orbit-temporada-01-11 "
            "--transcript 20. "
            "Si dejó un lote en segundo plano, pídele vigilarlo dentro del turno y "
            "reportar al acabar (no esperes sin turno). "
            "Si llegan reportes viejos, compáralos con el estado actual.",
        )
        self.assertEqual(fact.session_id, "orbit-temporada-01-11")

        # Simulate worst-case 60s tick alignment (+59s, +119s, +179s): detects by <= 179s
        tick_59 = detect(build_foto(worker_ts + timedelta(seconds=59))).hechos
        tick_119 = detect(build_foto(worker_ts + timedelta(seconds=119))).hechos
        tick_179 = detect(build_foto(worker_ts + timedelta(seconds=179))).hechos
        tick_239 = detect(build_foto(worker_ts + timedelta(seconds=239))).hechos
        self.assertEqual(tick_59, ())
        self.assertEqual(tick_119, ())
        self.assertEqual(len(tick_179), 1)
        self.assertEqual(len(tick_239), 1)
        # Identical fact_key across repeated ticks
        self.assertEqual(tick_179[0].fact_key, fact.fact_key)
        self.assertEqual(tick_239[0].fact_key, fact.fact_key)

        # Once orchestrator moves past 09:42:21Z -> 0 hechos
        after_orch_moves = detect(build_foto(
                worker_ts + timedelta(seconds=300),
                current_orch_ts=worker_ts + timedelta(seconds=1),
            )).hechos
        self.assertEqual(after_orch_moves, ())

    def test_real_stop_2_2026_11_22_175544z_worker_idle_before_161s_manual(self) -> None:
        worker_ts = _ts("2026-11-22T17:55:44Z")
        orch_ts = _ts("2026-11-22T17:54:19Z")
        foto_119 = _make_foto(
            worker_ts + timedelta(seconds=119),
            projects=(ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit"),),
            sessions=(
                _session(
                    "orbit-temporada-01-8",
                    "orbit-temporada-01",
                    role="orchestrator",
                    last_activity_at=orch_ts,
                ),
                _session(
                    "orbit-temporada-01-12",
                    "orbit-temporada-01",
                    role="worker",
                    status="idle",
                    activity="idle",
                    last_activity_at=worker_ts,
                ),
            ),
        )
        self.assertEqual(detect(foto_119).hechos, ())

        foto_120 = _make_foto(
            worker_ts + timedelta(seconds=120),
            projects=foto_119.projects,
            sessions=foto_119.sessions,
        )
        hechos = detect(foto_120).hechos
        self.assertEqual(len(hechos), 1)
        self.assertEqual(hechos[0].kind, "F1_worker_idle")
        self.assertEqual(hechos[0].target, "orchestrator")
        self.assertEqual(hechos[0].orchestrator_id, "orbit-temporada-01-8")
        self.assertEqual(
            hechos[0].fact_key,
            "f1:orbit-temporada-01:orbit-temporada-01-12:2026-11-22T17:55:44Z",
        )

    def test_real_stop_3_2026_11_22_182459z_worker_idle(self) -> None:
        worker_ts = _ts("2026-11-22T18:24:59Z")
        orch_ts = _ts("2026-11-22T17:58:25Z")
        sessions = (
            _session(
                "orbit-temporada-01-8",
                "orbit-temporada-01",
                role="orchestrator",
                last_activity_at=orch_ts,
            ),
            _session(
                "orbit-temporada-01-12",
                "orbit-temporada-01",
                role="worker",
                status="idle",
                activity="idle",
                last_activity_at=worker_ts,
            ),
        )
        projects = (ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit"),)

        self.assertEqual(
            detect(_make_foto(worker_ts + timedelta(seconds=119), projects=projects, sessions=sessions)).hechos,
            (),
        )
        hechos = detect(_make_foto(worker_ts + timedelta(seconds=120), projects=projects, sessions=sessions)).hechos
        self.assertEqual(len(hechos), 1)
        self.assertEqual(hechos[0].kind, "F1_worker_idle")
        self.assertEqual(
            hechos[0].fact_key,
            "f1:orbit-temporada-01:orbit-temporada-01-12:2026-11-22T18:24:59Z",
        )

    def test_real_stop_4_2026_11_22_062649z_pr712_approved_immediately(self) -> None:
        # 22:26 PST = 06:26:49Z: PR #712 approved on head 2a68493476da444b43054da2e8d7a50125c0eb61
        # with ci_state="passing", worker last_activity_at 05:26:39Z <= orch 06:23:32Z.
        head_sha = "2a68493476da444b43054da2e8d7a50125c0eb61"
        approved_ts = _ts("2026-11-22T06:26:49Z")
        orch_ts = _ts("2026-11-22T06:23:32Z")
        worker_ts = _ts("2026-11-22T05:26:39Z")

        projects = (ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit"),)
        sessions = (
            _session(
                "orbit-temporada-01-8",
                "orbit-temporada-01",
                role="orchestrator",
                last_activity_at=orch_ts,
            ),
            _session(
                "orbit-temporada-01-10",
                "orbit-temporada-01",
                role="worker",
                status="pr_open",
                activity="idle",
                last_activity_at=worker_ts,
                pr_numbers=(712,),
            ),
        )
        review = ReviewSnapshot(
            session_id="orbit-temporada-01-10",
            project_id="orbit-temporada-01",
            pr_number=712,
            target_sha=head_sha,
            run_id="run-712-approved",
            status="complete",
            verdict="approved",
            created_at=approved_ts,
        )
        pr = PrSnapshot(
            project_id="orbit-temporada-01",
            number=712,
            state="OPEN",
            head_sha=head_sha,
            ci_state="passing",
            updated_at=approved_ts,
        )

        # Emits ONLY 1 F2_pr_approved immediately (0s) and NO F1_worker_idle
        hechos = detect(_make_foto(
                approved_ts,
                projects=projects,
                sessions=sessions,
                reviews=(review,),
                open_prs=(pr,),
            )).hechos
        self.assertEqual(len(hechos), 1)
        self.assertEqual(hechos[0].kind, "F2_pr_approved")
        self.assertEqual(hechos[0].target, "orchestrator")
        self.assertEqual(hechos[0].orchestrator_id, "orbit-temporada-01-8")
        self.assertEqual(hechos[0].fact_key, f"f2a:orbit-temporada-01:pr712:{head_sha}")

        # ci_state="none" also qualifies for F2_pr_approved
        pr_none_ci = PrSnapshot(
            project_id="orbit-temporada-01",
            number=712,
            state="OPEN",
            head_sha=head_sha,
            ci_state="none",
            updated_at=approved_ts,
        )
        hechos_none = detect(_make_foto(
                approved_ts,
                projects=projects,
                sessions=sessions,
                reviews=(review,),
                open_prs=(pr_none_ci,),
            )).hechos
        self.assertEqual([h.kind for h in hechos_none], ["F2_pr_approved"])

        # Mismatched SHA does NOT emit F2_pr_approved
        stale_review = ReviewSnapshot(
            session_id="orbit-temporada-01-10",
            project_id="orbit-temporada-01",
            pr_number=712,
            target_sha="0000000000000000000000000000000000000000",
            run_id="run-712-old",
            status="complete",
            verdict="approved",
            created_at=approved_ts,
        )
        self.assertEqual(
            detect(_make_foto(
                    approved_ts,
                    projects=projects,
                    sessions=sessions,
                    reviews=(stale_review,),
                    open_prs=(pr,),
                )).hechos,
            (),
        )

        # Failing or pending CI does NOT emit F2_pr_approved
        for bad_ci in ("failing", "pending"):
            pr_bad_ci = PrSnapshot(
                project_id="orbit-temporada-01",
                number=712,
                state="OPEN",
                head_sha=head_sha,
                ci_state=bad_ci,  # type: ignore[arg-type]
                updated_at=approved_ts,
            )
            self.assertEqual(
                detect(_make_foto(
                        approved_ts,
                        projects=projects,
                        sessions=sessions,
                        reviews=(review,),
                        open_prs=(pr_bad_ci,),
                    )).hechos,
                (),
            )


class TestHechoSerializationAndDetectCli(unittest.TestCase):
    def test_hecho_round_trip_and_validation(self) -> None:
        hecho = Hecho(
            kind="F1_worker_idle",
            project_id="orbit-temporada-01",
            target="orchestrator",
            orchestrator_id="orbit-temporada-01-8",
            fact_key="f1:orbit-temporada-01:orbit-temporada-01-11:2026-11-22T09:42:21Z",
            detected_at=_ts("2026-11-22T09:44:21Z"),
            summary="worker orbit-temporada-01-11 idle for 120s",
        )
        raw = hecho.to_dict()
        self.assertTrue(raw["detected_at"].endswith("Z"))
        self.assertEqual(Hecho.from_dict(raw), hecho)

        bad_kind = dict(raw, kind="F9_unknown")
        with self.assertRaises(ValueError):
            Hecho.from_dict(bad_kind)

        bad_target = dict(raw, target="nobody")
        with self.assertRaises(ValueError):
            Hecho.from_dict(bad_target)

    def test_cli_detect_from_foto_and_prev_foto_json_and_human(self) -> None:
        t0 = _ts("2026-11-22T12:00:00Z")
        t1 = _ts("2026-11-22T12:03:00Z")
        sha = "2a68493476da444b43054da2e8d7a50125c0eb61"
        projects = (ProjectInfo(id="orbit-temporada-01", github_repo="gon0801/goncloud-Orbit"),)
        prev_foto = _make_foto(
            t0,
            projects=projects,
            sessions=(
                _session("orbit-temporada-01-8", "orbit-temporada-01", role="orchestrator", last_activity_at=t0),
                _session(
                    "orbit-temporada-01-11",
                    "orbit-temporada-01",
                    role="worker",
                    activity="active",
                    last_activity_at=t0,
                    pr_numbers=(712,),
                ),
            ),
            open_prs=(PrSnapshot("orbit-temporada-01", 712, "OPEN", sha, "pending", t0),),
        )
        curr_foto = _make_foto(
            t1,
            projects=projects,
            sessions=(
                _session("orbit-temporada-01-8", "orbit-temporada-01", role="orchestrator", last_activity_at=t0),
                _session(
                    "orbit-temporada-01-11",
                    "orbit-temporada-01",
                    role="worker",
                    status="merged",
                    activity="idle",
                    last_activity_at=_ts("2026-11-22T12:00:30Z"),
                    pr_numbers=(712,),
                ),
            ),
            open_prs=(PrSnapshot("orbit-temporada-01", 712, "OPEN", sha, "passing", t1),),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            prev_path = Path(tmpdir) / "prev.json"
            curr_path = Path(tmpdir) / "curr.json"
            prev_path.write_text(json.dumps(prev_foto.to_dict()), encoding="utf-8")
            curr_path.write_text(json.dumps(curr_foto.to_dict()), encoding="utf-8")

            buf_json = io.StringIO()
            rc = main(
                [
                    "detect",
                    "--json",
                    "--foto",
                    str(curr_path),
                    "--prev-foto",
                    str(prev_path),
                    "--idle-seconds",
                    "120",
                ],
                stdout=buf_json,
            )
            self.assertEqual(rc, EXIT_OK)
            payload = json.loads(buf_json.getvalue())
            self.assertEqual(payload["captured_at"], "2026-11-22T12:03:00Z")
            self.assertEqual(payload["machine"], "macbook-pro")
            self.assertEqual(payload["ao_version"], "0.15.3")
            kinds = [h["kind"] for h in payload["hechos"]]
            self.assertEqual(kinds, ["F1_worker_idle", "F2_ci_done"])
            # Every serialized hecho round-trips cleanly
            for item in payload["hechos"]:
                self.assertEqual(Hecho.from_dict(item).to_dict(), item)

            # Higher idle threshold filters out F1_worker_idle
            buf_high = io.StringIO()
            rc_high = main(
                [
                    "detect",
                    "--json",
                    "--foto",
                    str(curr_path),
                    "--idle-seconds",
                    "200",
                ],
                stdout=buf_high,
            )
            self.assertEqual(rc_high, EXIT_OK)
            self.assertEqual(json.loads(buf_high.getvalue())["hechos"], [])

            # Human output
            buf_human = io.StringIO()
            rc_human = main(
                ["detect", "--foto", str(curr_path), "--prev-foto", str(prev_path)],
                stdout=buf_human,
            )
            self.assertEqual(rc_human, EXIT_OK)
            out_text = buf_human.getvalue()
            self.assertIn("hechos=2", out_text)
            self.assertIn("F1_worker_idle", out_text)
            self.assertIn("F2_ci_done", out_text)

    def test_cli_detect_live_propagates_daemon_offline_and_contract_error(self) -> None:
        def offline_runner(cmd: list[str], timeout: float) -> CmdResult:
            return CmdResult(returncode=1, stdout="", stderr="connection refused")

        buf_off = io.StringIO()
        rc_off = main(["detect", "--json"], runner=offline_runner, ao_bin="/bin/ao", stdout=buf_off)
        self.assertEqual(rc_off, EXIT_DAEMON_OFFLINE)
        self.assertEqual(json.loads(buf_off.getvalue())["status"], "daemon_offline")

        def bad_contract_runner(cmd: list[str], timeout: float) -> CmdResult:
            if cmd[1] == "status":
                return CmdResult(returncode=0, stdout='{"state": "ready"}', stderr="")
            if cmd[1] == "--version":
                return CmdResult(returncode=0, stdout="ao version 0.15.3", stderr="")
            return CmdResult(returncode=0, stdout='{"wrong": []}', stderr="")

        buf_err = io.StringIO()
        rc_err = main(
            ["detect", "--json"],
            runner=bad_contract_runner,
            ao_bin="/bin/ao",
            stdout=buf_err,
        )
        self.assertEqual(rc_err, EXIT_CLI_CONTRACT_ERROR)
        self.assertEqual(json.loads(buf_err.getvalue())["status"], "cli_contract_error")


if __name__ == "__main__":
    unittest.main()
