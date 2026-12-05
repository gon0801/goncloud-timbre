"""The redacted production states stay neutral and stay loadable.

`tests/fixtures/state/{mac,mini,pc}/` are copies of the three production machines,
redacted with `tools/redact_state.py`. Every text leaf and every data key has to be
an alias, a date, a number, a 24-hex id, a known enum value, or a key built only from
those; the rule lives in `tools/redact_state.py::is_neutral`, so the tool and this
test cannot drift apart.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import unittest

from timbre.decide import fact_client_message_id
from timbre.ledger import Ledger
from timbre.models import Foto

ROOT = Path(__file__).resolve().parents[1]
STATE_FIXTURES = ROOT / "tests" / "fixtures" / "state"
MACHINES = ("mac", "mini", "pc")
FILES = ("state.json", "last_foto.json", "silence.json")


def _load_tool(name: str):
    spec = importlib.util.spec_from_file_location(f"tool_{name}", ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


redact_state = _load_tool("redact_state")


class TestTheStateFixturesAreNeutral(unittest.TestCase):
    def test_every_text_leaf_and_data_key_is_neutral(self) -> None:
        checked = 0
        for machine in MACHINES:
            for name in FILES:
                path = STATE_FIXTURES / machine / name
                with self.subTest(fixture=f"{machine}/{name}"):
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(redact_state.neutral_violations(payload), [])
                    checked += 1
        self.assertEqual(checked, 9)

    def test_the_rule_rejects_what_redaction_must_remove(self) -> None:
        for raw in (
            "cliente-ejemplo-32",
            "encargo-inventado-9x7k2m",
            "/Users/someone/dev/repo",
            "https://github.com/someone/private-repo",
            "ghp_0123456789abcdefABCDEF",
            "ao send --session cliente-ejemplo-32 --message hola",
            "Revisa el pedido del cliente",
            "f1:cliente-ejemplo:cliente-ejemplo-34:2026-11-23T19:36:16Z",
            "MacBook-Pro.local",
        ):
            with self.subTest(raw=raw):
                self.assertFalse(redact_state.is_neutral(raw))
        nested = {"sent_keys": {"f9:proj-1:sess-2": {"nota": "llamar al cliente"}}}
        self.assertEqual(
            redact_state.neutral_violations(nested),
            ["$.sent_keys.f9:proj-1:sess-2.nota = 'llamar al cliente'"],
        )

    def test_the_rule_accepts_the_shapes_the_fixtures_use(self) -> None:
        for raw in (
            "proj-3", "sess-104", "turn-7", "sha-12", "rpt-40", "run-2", "id-133", "machine-pc",
            "owner/repo-2", "<redactado>", "2026-11-23T00:33:42.443499Z", "0.15.3", "",
            "e3abf2e09a3ed9bdb3e9fdd0", "waiting_input", "F5_stalled_2h", "UTC+8",
            "f1:proj-4:sess-49:2026-11-23T00:33:42.443499Z", "f2b:proj-4:pr738:sha-1:passing",
            "cli_drift:machine-pc:0.15.3:ao session get sess-12 --transcript 60 --cap 400 --json",
            "nonstd:machine-mac:sess-57:waiting_input", "f5o:proj-2:2026-11-23T01:00:00Z:3",
        ):
            with self.subTest(raw=raw):
                self.assertTrue(redact_state.is_neutral(raw))


class TestTheRedactorKnowsTheF10Key(unittest.TestCase):
    def test_the_redactor_knows_the_f10_key(self) -> None:
        redactor = redact_state.Redactor("machine-pc")
        redactor.alias("proj", "proj-9")
        redactor.alias("sess", "sess-26")
        self.assertEqual(redactor.key("f10:proj-9:sess-26:turn-1"), "f10:proj-1:sess-1:turn-1")
        self.assertIn("F10_worker_dead", redact_state.ENUM_VALUES)
        self.assertIn("last_turn_reply", redact_state.FIELD_NAMES)
        self.assertIn("last_turn_asked_at", redact_state.FIELD_NAMES)
        self.assertTrue(redact_state.is_neutral("f10:proj-1:sess-1:turn-1"))


class TestTheStateFixturesLoad(unittest.TestCase):
    def test_the_three_states_load_and_keep_their_marks(self) -> None:
        # The fixtures are v1 files: loading one is a cold start that keeps every
        # `sent_keys` entry and adds no synthetic mark.
        counts = {}
        for machine in MACHINES:
            ledger = Ledger.load(STATE_FIXTURES / machine / "state.json")
            counts[machine] = len(ledger.marks)
        self.assertEqual(counts, {"mac": 169, "mini": 7, "pc": 256})

    def test_the_three_fotos_load(self) -> None:
        for machine in MACHINES:
            with self.subTest(machine=machine):
                payload = json.loads(
                    (STATE_FIXTURES / machine / "last_foto.json").read_text(encoding="utf-8")
                )
                foto = Foto.from_dict(payload)
                self.assertIsNotNone(foto)
                self.assertEqual(foto.machine, f"machine-{machine}")
                self.assertGreater(len(foto.sessions), 0)

    def test_every_client_message_id_is_the_hash_of_its_key(self) -> None:
        checked = 0
        for machine in MACHINES:
            ledger = Ledger.load(STATE_FIXTURES / machine / "state.json")
            for key, mark in ledger.marks.items():
                if mark.client_message_id is None:
                    continue
                with self.subTest(machine=machine, key=key):
                    self.assertEqual(mark.client_message_id, fact_client_message_id(key))
                checked += 1
        self.assertGreater(checked, 300)

    def test_the_unknown_field_of_gon_pc_survives_loading(self) -> None:
        ledger = Ledger.load(STATE_FIXTURES / "pc" / "state.json")
        self.assertTrue(any("nota" in mark.extra for _, mark in ledger.marks.items()))


if __name__ == "__main__":
    unittest.main()
