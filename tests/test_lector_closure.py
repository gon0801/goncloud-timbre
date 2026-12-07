"""Reading `CIERRE_ENCARGO:` and `REAPERTURA_ENCARGO:` through `read_foto`."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import unittest
from typing import Any

from timbre.guard import CmdResult
from timbre.lector import ao_client, read_foto
from timbre.models import FotoOk, parse_utc_timestamp

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.lector_fixtures import FakeRunner, _ao_status_ready, _ok  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ao_0159_session_get_60_orch_closed.json"
PROJECT = "proj-10"
ORCH = "sess-1"
WORKER = "sess-20"


def _ts(raw: str):
    return parse_utc_timestamp(raw)


def _orch_session() -> dict[str, Any]:
    return {
        "id": ORCH,
        "projectId": PROJECT,
        "role": "orchestrator",
        "status": "working",
        "activity": "idle",
        "isTerminated": False,
        "lastActivityAt": "2026-12-06T10:02:46Z",
        "updatedAt": "2026-12-06T10:02:46Z",
        "prs": [],
    }


def _worker_session() -> dict[str, Any]:
    return {
        "id": WORKER,
        "projectId": PROJECT,
        "role": "worker",
        "status": "working",
        "activity": "idle",
        "isTerminated": False,
        "lastActivityAt": "2026-12-06T10:01:23Z",
        "updatedAt": "2026-12-06T10:01:27Z",
        "prs": [],
    }


def _entry(
    entry_id: str,
    text: str,
    created_at: str = "2026-12-06T10:02:21Z",
    *,
    role: str = "assistant",
    kind: str = "message",
    origin: str = "provider",
    streaming: bool = False,
    turn_id: str = "turn-1",
    sequence: int = 598,
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "kind": kind,
        "role": role,
        "origin": origin,
        "streaming": streaming,
        "createdAt": created_at,
        "sequence": sequence,
        "turnId": turn_id,
        "text": text,
    }


def _transcript_payload(
    entries: list[dict[str, Any]],
    *,
    turns: list[dict[str, Any]] | None = None,
    order: str = "oldest_first",
    include_turns: bool = True,
) -> dict[str, Any]:
    tr: dict[str, Any] = {
        "order": order,
        "entries": entries,
    }
    if include_turns:
        tr["turns"] = (
            turns
            if turns is not None
            else [
                {
                    "id": "turn-1",
                    "state": "completed",
                    "requestedAt": "2026-12-06T10:01:47Z",
                    "startedAt": "2026-12-06T10:01:47Z",
                    "completedAt": "2026-12-06T10:02:46Z",
                }
            ]
        )
    return {"transcript": tr}


class TestClosureReading(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture_payload: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def _base_responses(
        self,
        sessions: list[dict[str, Any]] | None = None,
        *,
        orch_payload: dict[str, Any] | CmdResult | None = None,
        worker_payload: dict[str, Any] | None = None,
    ) -> dict[tuple[str, ...], CmdResult]:
        sess_list = sessions if sessions is not None else [_orch_session()]
        responses: dict[tuple[str, ...], CmdResult] = {
            ("/bin/ao", "status", "--json"): _ok(_ao_status_ready()),
            ("/bin/ao", "--version"): CmdResult(0, "ao version 0.15.9\n", ""),
            ("/bin/ao", "project", "ls", "--json"): _ok({"projects": [{"id": PROJECT}]}),
            ("/bin/ao", "project", "get", PROJECT, "--json"): _ok(
                {"project": {"id": PROJECT, "repo": None}}
            ),
            ("/bin/ao", "session", "ls", "-a", "--include-terminated", "--json"): _ok(
                {"data": sess_list}
            ),
        }
        if orch_payload is not None:
            responses[
                ("/bin/ao", "session", "get", ORCH, "--transcript", "60", "--cap", "400", "--json")
            ] = orch_payload if isinstance(orch_payload, CmdResult) else _ok(orch_payload)
        if worker_payload is not None:
            responses[
                ("/bin/ao", "session", "get", WORKER, "--transcript", "60", "--cap", "400", "--json")
            ] = _ok(worker_payload)
            responses[("/bin/ao", "review", "ls", WORKER, "--json")] = _ok({"reviews": []})
        return responses

    def _read_orch(
        self,
        responses: dict[tuple[str, ...], CmdResult],
    ) -> tuple[Any, FakeRunner]:
        runner = FakeRunner(responses)
        outcome = read_foto(ao_client(runner, "/bin/ao"))
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        orch = next(s for s in outcome.foto.sessions if s.id == ORCH)
        return orch, runner

    def test_reads_closure_signal_from_real_orchestrator_fixture(self) -> None:
        from timbre.models import ClosureSignal

        orch, _ = self._read_orch(self._base_responses(orch_payload=self.fixture_payload))
        self.assertEqual(
            orch.closure,
            ClosureSignal(
                id="id-4",
                kind="closed",
                declared_at=_ts("2026-12-06T10:02:21Z"),
                summary="18 PRs integrados en main, auditoría final aprobada y 0 PRs abiertos.",
            ),
        )

    def test_reopen_marker_after_closure_returns_reopened(self) -> None:
        from timbre.models import ClosureSignal

        payload = _transcript_payload(
            [
                _entry("id-4", "CIERRE_ENCARGO: Bloque 1 cerrado.", "2026-12-06T10:02:21Z", sequence=598),
                _entry(
                    "id-5",
                    "REAPERTURA_ENCARGO: Nuevo bug reportado por David.",
                    "2026-12-06T10:15:00Z",
                    sequence=599,
                ),
            ]
        )
        orch, _ = self._read_orch(self._base_responses(orch_payload=payload))
        self.assertEqual(
            orch.closure,
            ClosureSignal(
                id="id-5",
                kind="reopened",
                declared_at=_ts("2026-12-06T10:15:00Z"),
                summary="Nuevo bug reportado por David.",
            ),
        )

    def test_second_closure_after_reopen_returns_newest_closed_id(self) -> None:
        from timbre.models import ClosureSignal

        payload = _transcript_payload(
            [
                _entry("id-4", "CIERRE_ENCARGO: Encargo 1.", "2026-12-06T10:02:21Z", sequence=598),
                _entry("id-5", "REAPERTURA_ENCARGO: Ajuste.", "2026-12-06T10:15:00Z", sequence=599),
                _entry("id-6", "CIERRE_ENCARGO: Encargo 2 desplegado.", "2026-12-06T11:00:00Z", sequence=600),
            ]
        )
        orch, _ = self._read_orch(self._base_responses(orch_payload=payload))
        self.assertEqual(
            orch.closure,
            ClosureSignal(
                id="id-6",
                kind="closed",
                declared_at=_ts("2026-12-06T11:00:00Z"),
                summary="Encargo 2 desplegado.",
            ),
        )

    def test_markers_in_code_fences_quotes_or_user_messages_are_ignored(self) -> None:
        non_declarations = [
            "```text\nCIERRE_ENCARGO: ejemplo en bloque\n```",
            "~~~\nCIERRE_ENCARGO: ejemplo con tildes\n~~~",
            "- CIERRE_ENCARGO: ejemplo en viñeta",
            "> CIERRE_ENCARGO: ejemplo en cita",
            "**CIERRE_ENCARGO:** ejemplo en negritas",
            "`CIERRE_ENCARGO: ejemplo inline`",
            "  CIERRE_ENCARGO: ejemplo indentado",
            "Cuando termines escribe CIERRE_ENCARGO: resumen",
        ]
        entries = [
            _entry(f"id-{i}", text, f"2026-12-06T10:0{i}:00Z", sequence=500 + i)
            for i, text in enumerate(non_declarations, start=1)
        ]
        entries.append(
            _entry(
                "id-user",
                "CIERRE_ENCARGO: enviado por usuario",
                "2026-12-06T10:20:00Z",
                role="user",
                origin="human",
                sequence=520,
            )
        )
        entries.append(
            _entry(
                "id-act",
                "CIERRE_ENCARGO: actividad",
                "2026-12-06T10:21:00Z",
                role="assistant",
                kind="activity",
                sequence=521,
            )
        )
        orch, _ = self._read_orch(self._base_responses(orch_payload=_transcript_payload(entries)))
        self.assertIsNone(orch.closure)

    def test_template_echo_placeholder_summary_is_ignored(self) -> None:
        from timbre.models import ClosureSignal

        # Echoing the synced rules template must never close the project.
        template_entries = [
            _entry(
                "id-tpl-1",
                "CIERRE_ENCARGO: <resumen breve para David en una linea>",
                "2026-12-06T10:02:00Z",
                sequence=590,
            ),
            _entry(
                "id-tpl-2",
                "CIERRE_ENCARGO: <...>",
                "2026-12-06T10:02:05Z",
                sequence=591,
            ),
            _entry(
                "id-tpl-3",
                "REAPERTURA_ENCARGO: <motivo>",
                "2026-12-06T10:02:10Z",
                sequence=592,
            ),
        ]
        orch, _ = self._read_orch(
            self._base_responses(orch_payload=_transcript_payload(template_entries))
        )
        self.assertIsNone(orch.closure)

        # Echoing the template after a real closure must not overwrite the real closure.
        preserved = _transcript_payload(
            [
                _entry("id-real", "CIERRE_ENCARGO: Despliegue en <prod> verificado.", "2026-12-06T10:02:21Z", sequence=598),
                _entry(
                    "id-echo",
                    "CIERRE_ENCARGO: <resumen breve para David en una linea>\nREAPERTURA_ENCARGO: <motivo>",
                    "2026-12-06T10:10:00Z",
                    sequence=599,
                ),
            ]
        )
        orch2, _ = self._read_orch(self._base_responses(orch_payload=preserved))
        self.assertEqual(
            orch2.closure,
            ClosureSignal(
                id="id-real",
                kind="closed",
                declared_at=_ts("2026-12-06T10:02:21Z"),
                summary="Despliegue en <prod> verificado.",
            ),
        )

    def test_worker_messages_never_produce_closure_signal(self) -> None:
        worker_payload = _transcript_payload(
            [_entry("id-w", "CIERRE_ENCARGO: intento desde trabajador.", "2026-12-06T10:02:21Z")]
        )
        responses = self._base_responses(
            sessions=[_orch_session(), _worker_session()],
            orch_payload=_transcript_payload([]),
            worker_payload=worker_payload,
        )
        outcome = read_foto(ao_client(FakeRunner(responses), "/bin/ao"))
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        worker = next(s for s in outcome.foto.sessions if s.id == WORKER)
        self.assertIsNone(worker.closure)

    def test_streaming_or_open_turn_closure_waits_for_completion(self) -> None:
        streaming_payload = _transcript_payload(
            [
                _entry(
                    "id-stream",
                    "CIERRE_ENCARGO: a medias",
                    "2026-12-06T10:02:21Z",
                    streaming=True,
                )
            ]
        )
        orch_s, _ = self._read_orch(self._base_responses(orch_payload=streaming_payload))
        self.assertIsNone(orch_s.closure)

        open_turn_payload = _transcript_payload(
            [_entry("id-open", "CIERRE_ENCARGO: turno aun abierto", "2026-12-06T10:02:21Z", turn_id="turn-open")],
            turns=[
                {
                    "id": "turn-open",
                    "state": "running",
                    "requestedAt": "2026-12-06T10:01:47Z",
                    "startedAt": "2026-12-06T10:01:47Z",
                }
            ],
        )
        orch_o, _ = self._read_orch(self._base_responses(orch_payload=open_turn_payload))
        self.assertIsNone(orch_o.closure)

    def test_short_first_line_closure_in_long_message_needs_no_uncapped_reread(self) -> None:
        orch, runner = self._read_orch(self._base_responses(orch_payload=self.fixture_payload))
        self.assertIsNotNone(orch.closure)
        cap_zero = [
            call for call in runner.calls if call[:4] == ("/bin/ao", "session", "get", ORCH) and "--cap" in call and call[call.index("--cap") + 1] == "0"
        ]
        self.assertEqual(cap_zero, [])

    def test_truncated_closure_line_rereads_uncapped_and_fails_open_on_error(self) -> None:
        from timbre.models import ClosureSignal

        truncated_text = (
            "CIERRE_ENCARGO: Resumen muy largo "
            "[... 420 chars omitted; full entry: ao session get sess-1 --transcript 1 --before 598 --cap 0 ...] "
            "final"
        )
        full_text = "CIERRE_ENCARGO: Resumen completo tras releer sin recorte de caracteres."
        capped_payload = _transcript_payload([_entry("id-4", truncated_text)])
        full_payload = _transcript_payload([_entry("id-4", full_text)])

        # Success on --cap 0 recovers the full summary.
        responses = self._base_responses(orch_payload=capped_payload)
        cap0_key = ("/bin/ao", "session", "get", ORCH, "--transcript", "60", "--cap", "0", "--json")
        responses[cap0_key] = _ok(full_payload)
        orch, runner = self._read_orch(responses)
        self.assertIn(cap0_key, runner.calls)
        self.assertEqual(
            orch.closure,
            ClosureSignal(
                id="id-4",
                kind="closed",
                declared_at=_ts("2026-12-06T10:02:21Z"),
                summary="Resumen completo tras releer sin recorte de caracteres.",
            ),
        )

        # Failure on --cap 0 fails open (closure is None, never leaks omission marker).
        failed_responses = self._base_responses(orch_payload=capped_payload)
        failed_responses[cap0_key] = CmdResult(124, "", "command timed out after 10.0s")
        orch_fail, _ = self._read_orch(failed_responses)
        self.assertIsNone(orch_fail.closure)

    def test_old_truncated_closure_superseded_by_intact_declaration_needs_no_uncapped_reread(
        self,
    ) -> None:
        from timbre.models import ClosureSignal

        payload = _transcript_payload(
            [
                _entry(
                    "id-old",
                    "CIERRE_ENCARGO: viejo [... 120 chars omitted ...] fin",
                    "2026-12-06T09:00:00Z",
                    sequence=500,
                ),
                _entry(
                    "id-new",
                    "REAPERTURA_ENCARGO: Seguimos con bloque 2.",
                    "2026-12-06T10:00:00Z",
                    sequence=550,
                ),
            ]
        )
        orch, runner = self._read_orch(self._base_responses(orch_payload=payload))
        self.assertEqual(
            orch.closure,
            ClosureSignal(
                id="id-new",
                kind="reopened",
                declared_at=_ts("2026-12-06T10:00:00Z"),
                summary="Seguimos con bloque 2.",
            ),
        )
        cap_zero = [call for call in runner.calls if "--cap" in call and call[call.index("--cap") + 1] == "0"]
        self.assertEqual(cap_zero, [])

    def test_undated_or_unidentified_declaration_fails_open(self) -> None:
        # An undated reopen after a valid closure must clear closure (never stay closed).
        undated_reopen = _transcript_payload(
            [
                _entry("id-4", "CIERRE_ENCARGO: Listo.", "2026-12-06T10:02:21Z", sequence=598),
                {
                    "id": "id-5",
                    "kind": "message",
                    "role": "assistant",
                    "origin": "provider",
                    "streaming": False,
                    "createdAt": "no-es-fecha",
                    "sequence": 599,
                    "text": "REAPERTURA_ENCARGO: Reabro.",
                },
            ]
        )
        orch, _ = self._read_orch(self._base_responses(orch_payload=undated_reopen))
        self.assertIsNone(orch.closure)

        # Missing id/turnId/sequence or colon in id fails open.
        for bad_entry in (
            {
                "kind": "message",
                "role": "assistant",
                "createdAt": "2026-12-06T10:02:21Z",
                "text": "CIERRE_ENCARGO: Sin identificador.",
            },
            {
                "id": "bad:colon",
                "kind": "message",
                "role": "assistant",
                "createdAt": "2026-12-06T10:02:21Z",
                "turnId": "turn-1",
                "sequence": 598,
                "text": "CIERRE_ENCARGO: Con dos puntos.",
            },
        ):
            with self.subTest(bad_entry=bad_entry):
                orch_bad, _ = self._read_orch(
                    self._base_responses(orch_payload=_transcript_payload([bad_entry]))
                )
                self.assertIsNone(orch_bad.closure)

    def test_invalid_entries_or_order_leaves_closure_none(self) -> None:
        for payload in (
            _transcript_payload([_entry("id-4", "CIERRE_ENCARGO: Listo.")], order="newest_first"),
            {"transcript": {"order": "oldest_first", "entries": "not-a-list", "turns": []}},
            {"transcript": {"order": "oldest_first", "turns": []}},
        ):
            with self.subTest(payload=payload):
                orch, _ = self._read_orch(self._base_responses(orch_payload=payload))
                self.assertIsNone(orch.closure)

    def test_no_durable_transcript_leaves_closure_none(self) -> None:
        orch, _ = self._read_orch(
            self._base_responses(
                orch_payload=CmdResult(1, "", "this session has no durable transcript")
            )
        )
        self.assertIsNone(orch.closure)

    def test_closure_is_read_from_the_widest_window(self) -> None:
        from timbre.models import ClosureSignal

        no_turns_60 = _transcript_payload([], include_turns=False)
        no_turns_120 = _transcript_payload(
            [_entry("id-4", "CIERRE_ENCARGO: Leido en ventana 120.", "2026-12-06T10:02:21Z")],
            include_turns=False,
        )
        responses = self._base_responses(orch_payload=no_turns_60)
        responses[
            ("/bin/ao", "session", "get", ORCH, "--transcript", "120", "--cap", "400", "--json")
        ] = _ok(no_turns_120)
        orch, _ = self._read_orch(responses)
        self.assertEqual(
            orch.closure,
            ClosureSignal(
                id="id-4",
                kind="closed",
                declared_at=_ts("2026-12-06T10:02:21Z"),
                summary="Leido en ventana 120.",
            ),
        )

    def test_truncated_closure_without_turns_rereads_the_widest_window_uncapped(self) -> None:
        from timbre.models import ClosureSignal

        truncated = "CIERRE_ENCARGO: Resumen [... 120 chars omitted ...] final"
        full = "CIERRE_ENCARGO: Resumen completo sin recorte."
        no_turns_60 = _transcript_payload([_entry("id-4", truncated)], include_turns=False)
        no_turns_120 = _transcript_payload(
            [_entry("id-4", truncated, "2026-12-06T10:02:21Z")], include_turns=False
        )
        full_120 = _transcript_payload(
            [_entry("id-4", full, "2026-12-06T10:02:21Z")], include_turns=False
        )
        cap_400 = ("/bin/ao", "session", "get", ORCH, "--transcript", "120", "--cap", "400", "--json")
        cap_0 = ("/bin/ao", "session", "get", ORCH, "--transcript", "120", "--cap", "0", "--json")

        responses = self._base_responses(orch_payload=no_turns_60)
        responses[cap_400] = _ok(no_turns_120)
        responses[cap_0] = _ok(full_120)
        orch, runner = self._read_orch(responses)
        self.assertIn(cap_0, runner.calls)
        self.assertEqual(
            orch.closure,
            ClosureSignal(
                id="id-4",
                kind="closed",
                declared_at=_ts("2026-12-06T10:02:21Z"),
                summary="Resumen completo sin recorte.",
            ),
        )

        failed = self._base_responses(orch_payload=no_turns_60)
        failed[cap_400] = _ok(no_turns_120)
        failed[cap_0] = CmdResult(124, "", "command timed out after 10.0s")
        orch_fail, _ = self._read_orch(failed)
        self.assertIsNone(orch_fail.closure)


if __name__ == "__main__":
    unittest.main()
