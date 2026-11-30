"""AO's stored reports, read `mode=ro` and never allowed to stop the tick."""

from __future__ import annotations

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from timbre.cli import EXIT_CLI_CONTRACT_ERROR, EXIT_DAEMON_OFFLINE, EXIT_OK, main
from timbre.detector import detect
from timbre.ledger import Baseline
from timbre.lector import (
    MACOS_AO_FALLBACK,
    parse_github_repo,
    parse_utc_timestamp,
    read_foto,
    resolve_ao_binary,
    resolve_gh_binary,
)
from timbre.guard import CmdResult
from timbre.prs import reduce_ci_rollup
from timbre.models import (
    SCHEMA_VERSION,
    CliContractError,
    DaemonOffline,
    Foto,
    FotoOk,
    GapScope,
    ReadGap,
    format_utc_timestamp,
)
from timbre.quota import classify_provider_stop

import sys

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.lector_fixtures import *  # noqa: E402,F401,F403


class TestThePendingReportsRead(unittest.TestCase):
    """A report AO never delivered shows up only in ao.db, read without writing.

    Real values from 2026-11-24 on Gon-PC: three `needs_input` reports for
    `goncloud-orbit-40` with delivery_state `pending`.
    """

    PROJECT = "goncloud-orbit"
    ORCH = "goncloud-orbit-39"
    WORKER = "goncloud-orbit-40"
    REPORT = (
        "rpt_9b1a5e42-b41b-4ea8-87dc-e08875e27e5b",
        "goncloud-orbit-40",
        "goncloud-orbit",
        "needs_input",
        "2026-11-24 17:44:15.6168078 +0000 UTC",
        "pending",
    )

    def _write_db(self, path: Path, rows: list[tuple[str, ...]], *, schema: bool = True) -> None:
        conn = sqlite3.connect(path)
        try:
            if schema:
                conn.execute(
                    "CREATE TABLE reports (id TEXT PRIMARY KEY, session_id TEXT NOT NULL,"
                    " project_id TEXT NOT NULL, state TEXT NOT NULL DEFAULT '',"
                    " note TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',"
                    " created_at TIMESTAMP NOT NULL, delivery_state TEXT NOT NULL DEFAULT 'pending',"
                    " available_at TIMESTAMP NOT NULL)"
                )
                for row in rows:
                    conn.execute(
                        "INSERT INTO reports (id, session_id, project_id, state, note,"
                        " created_at, available_at, delivery_state) VALUES (?,?,?,?,?,?,?,?)",
                        (*row[:4], "nota de prueba", row[4], row[4], row[5]),
                    )
                conn.commit()
        finally:
            conn.close()

    def _responses(self, data_dir: str | None) -> dict[tuple[str, ...], CmdResult]:
        status = _ao_status_ready()
        if data_dir is not None:
            status["dataDir"] = data_dir
        return {
            ("/bin/ao", "status", "--json"): _ok(status),
            ("/bin/ao", "--version"): _ao_version_ok(),
            ("/bin/ao", "project", "ls", "--json"): _ok({"projects": [{"id": self.PROJECT}]}),
            ("/bin/ao", "project", "get", self.PROJECT, "--json"): _ok(
                {"project": {"id": self.PROJECT, "repo": None}}
            ),
            ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                {
                    "data": [
                        {
                            "id": self.ORCH,
                            "projectId": self.PROJECT,
                            "role": "orchestrator",
                            "status": "idle",
                            "activity": "idle",
                            "prs": [],
                            "isTerminated": False,
                            "lastActivityAt": "2026-11-24T17:17:18Z",
                            "updatedAt": "2026-11-24T17:17:18Z",
                        },
                        {
                            "id": self.WORKER,
                            "projectId": self.PROJECT,
                            "role": "worker",
                            "status": "working",
                            "activity": "idle",
                            "prs": [{"number": 755}],
                            "isTerminated": False,
                            "lastActivityAt": "2026-11-24T17:14:45.362816Z",
                            "updatedAt": "2026-11-24T17:14:45.362816Z",
                        },
                    ]
                }
            ),
            ("/bin/ao", "review", "ls", self.WORKER, "--json"): _ok({"reviews": []}),
        }

    def test_it_reads_the_pending_report_with_its_real_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._write_db(Path(td) / "ao.db", [self.REPORT])
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            self.assertIsInstance(outcome, FotoOk)
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.reports_error, None)
            self.assertEqual(len(outcome.foto.pending_reports), 1)
            report = outcome.foto.pending_reports[0]
            self.assertEqual(report.id, self.REPORT[0])
            self.assertEqual(report.session_id, self.WORKER)
            self.assertEqual(report.project_id, self.PROJECT)
            self.assertEqual(report.state, "needs_input")
            self.assertEqual(
                format_utc_timestamp(report.created_at), "2026-11-24T17:44:15.616807Z"
            )

    def test_a_delivered_report_is_not_pending(self) -> None:
        acknowledged = (*self.REPORT[:5], "acknowledged")
        with tempfile.TemporaryDirectory() as td:
            self._write_db(Path(td) / "ao.db", [acknowledged])
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.pending_reports, ())

    def test_a_report_of_an_unknown_session_is_skipped(self) -> None:
        ghost = ("rpt_ghost", "sesion-que-no-existe", self.PROJECT, "needs_input",
                 "2026-11-24 17:44:15.6168078 +0000 UTC", "pending")
        with tempfile.TemporaryDirectory() as td:
            self._write_db(Path(td) / "ao.db", [ghost, self.REPORT])
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            assert isinstance(outcome, FotoOk)
            self.assertEqual([r.id for r in outcome.foto.pending_reports], [self.REPORT[0]])

    def test_no_data_dir_means_no_reports_and_no_error(self) -> None:
        outcome = read_foto(runner=FakeRunner(self._responses(None)), ao_bin="/bin/ao")
        assert isinstance(outcome, FotoOk)
        self.assertEqual(outcome.foto.pending_reports, ())
        self.assertIsNone(outcome.foto.reports_error)

    def test_a_missing_database_is_not_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.pending_reports, ())
            self.assertIsNone(outcome.foto.reports_error)

    def test_an_unreadable_database_degrades_to_an_error_field(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "ao.db").write_bytes(b"this is not a database")
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            self.assertIsInstance(outcome, FotoOk)
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.pending_reports, ())
            self.assertIsNotNone(outcome.foto.reports_error)
            self.assertIn("reportes", str(outcome.foto.reports_error))

    def test_a_database_without_the_reports_table_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._write_db(Path(td) / "ao.db", [], schema=False)
            outcome = read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            assert isinstance(outcome, FotoOk)
            self.assertEqual(outcome.foto.pending_reports, ())
            self.assertIsNotNone(outcome.foto.reports_error)

    def test_the_read_never_writes_to_ao(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "ao.db"
            self._write_db(db_path, [self.REPORT])
            before = db_path.read_bytes()
            read_foto(runner=FakeRunner(self._responses(td)), ao_bin="/bin/ao")
            self.assertEqual(db_path.read_bytes(), before)
            self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["ao.db"])


if __name__ == "__main__":
    unittest.main()
