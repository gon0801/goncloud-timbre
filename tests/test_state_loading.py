"""One reader for a persisted JSON object, and the messages its loaders report.

`read_json_object` decides what "missing" and "corrupt" mean for `SilenceStore.load`
and `Ledger.load`, so both loaders are pinned to it here, message included.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from timbre.ledger import Ledger
from timbre.store import (
    SilenceStore,
    StateCorruptionError,
    read_json_object,
)


def _truncated_detail(path: Path) -> str:
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return str(exc)
    raise AssertionError("the fixture must not be valid JSON")


class TestReadJsonObject(unittest.TestCase):
    def test_a_missing_file_is_not_a_corrupt_one(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(read_json_object(Path(td) / "absent.json"))

    def test_it_reads_a_byte_order_marker_off_the_object(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text('\ufeff{"version": 2, "sent_keys": {}}', encoding="utf-8")
            self.assertEqual(read_json_object(path), {"version": 2, "sent_keys": {}})

    def test_a_truncated_object_raises_with_the_json_detail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text("{truncated", encoding="utf-8")
            with self.assertRaises(StateCorruptionError) as ctx:
                read_json_object(path)
            self.assertEqual(
                str(ctx.exception),
                f"corrupt state file {path}: {_truncated_detail(path)}",
            )

    def test_a_non_object_raises_with_the_type_it_found(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "silence.json"
            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(StateCorruptionError) as ctx:
                read_json_object(path)
            self.assertEqual(
                str(ctx.exception),
                f"corrupt state file {path}: expected JSON object, got list",
            )


class TestTheLoadersReportTheReaderMessages(unittest.TestCase):
    def test_a_missing_file_is_the_empty_ledger_and_silence_store(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            silence_path = Path(td) / "silence.json"
            self.assertEqual(Ledger.load(state_path).to_dict(), Ledger().to_dict())
            self.assertEqual(SilenceStore.load(silence_path), SilenceStore())

    def test_both_loaders_report_the_reader_messages(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            silence_path = Path(td) / "silence.json"
            state_path.write_text("{truncated", encoding="utf-8")
            silence_path.write_text("[]", encoding="utf-8")
            cases = (
                (
                    Ledger.load,
                    state_path,
                    f"corrupt state file {state_path}: {_truncated_detail(state_path)}",
                ),
                (
                    SilenceStore.load,
                    silence_path,
                    f"corrupt state file {silence_path}: expected JSON object, got list",
                ),
            )
            for load, path, message in cases:
                with self.subTest(loader=load.__qualname__):
                    with self.assertRaises(StateCorruptionError) as ctx:
                        load(path)
                    self.assertEqual(str(ctx.exception), message)


if __name__ == "__main__":
    unittest.main()
