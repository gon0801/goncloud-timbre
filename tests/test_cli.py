"""`timbre detect --state-dir` must show the plan a dry-run tick would deliver.

Both commands run the same `decide()` and the same delivery against a `DryOutlet`, so
their actions have to agree one for one — the quota notice, a busy coordinator, an
escalation included (plan §3.2, §5 #9, §7 PR8).
"""

from __future__ import annotations

from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from timbre.cli import (
    EXIT_CLI_CONTRACT_ERROR,
    main,
)
from timbre.ao import AoClient
from timbre.ledger import (
    Ledger,
    Mark,
)
from timbre.lector import (
    ao_client,
    read_foto,
)
from timbre.quota import (
    ProviderStopKind,
    QuotaBook,
    QuotaWait,
)
from timbre.store import atomic_write_json
from timbre.tick import TickEnv

from support import _utc
from support.ao_world import (
    AoWorld,
    WorldFault,
    WorldPr,
    WorldProject,
    WorldSession,
)

REPO = "owner/repo-1"


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _turn(turn_id: str, state: str, started: datetime, completed: datetime | None) -> dict:
    turn: dict = {"id": turn_id, "state": state, "requestedAt": _stamp(started)}
    if completed is not None:
        turn["completedAt"] = _stamp(completed)
    return turn


# Pinned clock for CLI ticks and previews: past the 2-hour F5 threshold from 10:48
# and within the 7-day Marks.prune TTL of every fixture timestamp.
NOW = _utc(2026, 11, 29, 13, 0)


class _CliCase(unittest.TestCase):
    """A state directory, a world, and the two commands run against them."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name)
        self.world = AoWorld()
        self.now = NOW
        real_build = TickEnv.build

        def _pinned_build(*args: object, **kwargs: object) -> TickEnv:
            if kwargs.get("now") is None:
                kwargs["now"] = lambda: self.now
            return real_build(*args, **kwargs)

        patcher = mock.patch.object(TickEnv, "build", side_effect=_pinned_build)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _cli(self, args: list[str], code: int = 0) -> dict:
        buf = io.StringIO()
        self.assertEqual(
            main(
                args,
                runner=self.world,
                notifier=self.world.notifier,
                ao_bin="ao",
                gh_bin="gh",
                stdout=buf,
            ),
            code,
        )
        return json.loads(buf.getvalue())

    def real_tick(self) -> dict:
        return self._cli(["tick", "--state-dir", str(self.state_dir), "--json"])

    def dry_tick(self) -> dict:
        return self._cli(["tick", "--dry-run", "--state-dir", str(self.state_dir), "--json"])

    def detect(self) -> dict:
        return self._cli(["detect", "--state-dir", str(self.state_dir), "--json"])

    def assert_same_plan(self) -> dict:
        """Both commands announce the same actions, keys, cids and hold reasons."""
        dry = self.dry_tick()
        detected = self.detect()
        self.assertEqual(detected["actions"], dry["actions"])
        self.assertEqual(detected["hechos_count"], dry["hechos_count"])
        return {"dry": dry, "detect": detected}

    @staticmethod
    def events(payload: dict, name: str) -> list[dict]:
        return [action for action in payload["actions"] if action["event"] == name]


class TestDetectReproducesTheDryRunTick(_CliCase):
    """One real state with facts, silences/dedup and a grouped notice."""

    def setUp(self) -> None:
        super().setUp()
        world = self.world
        world.projects["proj-a"] = WorldProject(id="proj-a", repo=f"https://github.com/{REPO}")
        world.projects["proj-b"] = WorldProject(id="proj-b")
        world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 40)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 40)),
        )
        world.sessions["w-a"] = WorldSession(
            id="w-a",
            project_id="proj-a",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 30)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 41)),
            prs=[12],
            turns=[_turn("t-a", "completed", _utc(2026, 11, 29, 10, 20), _utc(2026, 11, 29, 10, 30))],
        )
        world.sessions["orch-b"] = WorldSession(
            id="orch-b",
            project_id="proj-b",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 40)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 40)),
        )
        world.sessions["w-b"] = WorldSession(
            id="w-b",
            project_id="proj-b",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 20)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 41)),
            turns=[_turn("t-b", "completed", _utc(2026, 11, 29, 10, 10), _utc(2026, 11, 29, 10, 20))],
        )
        world.prs.append(WorldPr(REPO, 12, "sha-12", "pending", _stamp(_utc(2026, 11, 29, 10, 35))))
        world.prs.append(WorldPr(REPO, 13, "sha-13", "pending", _stamp(_utc(2026, 11, 29, 10, 35))))

        # One real tick proves the F1 of `w-a`, so the next tick has a delivered fact to
        # dedupe and a CI edge pending -> done to group with a fresh F1.
        self.assertEqual(self.real_tick()["status"], "ok")
        # A new idle spell of `w-a`: its F1 has a fresh key, and the CI edge that finished
        # in this tick goes with it in one notice. `w-b` gets a fresh spell too, which
        # `proj-b`'s silence has to hold.
        world.sessions["w-a"].last_activity_at = _stamp(_utc(2026, 11, 29, 10, 48))
        world.sessions["w-a"].updated_at = _stamp(_utc(2026, 11, 29, 10, 49))
        world.sessions["w-a"].prs = [12, 13]
        world.sessions["w-b"].last_activity_at = _stamp(_utc(2026, 11, 29, 10, 48))
        world.sessions["w-b"].updated_at = _stamp(_utc(2026, 11, 29, 10, 49))
        world.prs[1] = WorldPr(REPO, 13, "sha-13", "passing", _stamp(_utc(2026, 11, 29, 10, 48)))
        atomic_write_json(
            self.state_dir / "silence.json",
            {"version": 1, "entries": {"proj-b": {"reason": "manual", "at": _stamp(_utc(2026, 11, 29, 10, 49))}}},
        )

    def test_detect_reproduces_the_dry_run_tick(self) -> None:
        before = sorted(path.name for path in self.state_dir.iterdir())
        both = self.assert_same_plan()
        after = sorted(path.name for path in self.state_dir.iterdir())
        self.assertEqual(before, after, "detect must not write or create a file")

        # The grouped notice of `proj-a` carries its F1 and its F2b under one key, and
        # its cid is the hash of that key: both sides say so with literals.
        sends = [
            action
            for action in self.events(both["detect"], "dry_run_ao_send")
            if action["kind"] == "F1_worker_idle+F2_ci_done"
        ]
        self.assertEqual(len(sends), 1)
        self.assertEqual(
            sends[0]["fact_key"],
            "f1:proj-a:w-a:2026-11-29T10:48:00Z|f2b:proj-a:pr13:sha-13:passing",
        )
        self.assertEqual(sends[0]["client_message_id"], "b2b956f1bd2710809b027ec5")
        self.assertEqual(sends[0]["project_id"], "proj-a")
        self.assertEqual(both["dry"]["hechos_count"], 7)

        # The silenced project keeps its facts, with the reason as the event name.
        held = self.events(both["detect"], "suppressed_silenced")
        keys = sorted(action["fact_key"] for action in held)
        self.assertEqual(
            keys,
            [
                "f1:proj-b:w-b:2026-11-29T10:48:00Z",
                "f5:proj-b:2026-11-29T10:48:00Z:0",
                "f5o:proj-b:2026-11-29T10:48:00Z:0",
            ],
        )
        self.assertTrue(all(action["project_id"] == "proj-b" for action in held))

    def test_the_human_output_shows_the_same_plan(self) -> None:
        buf = io.StringIO()
        code = main(
            ["detect", "--state-dir", str(self.state_dir)],
            runner=self.world,
            notifier=self.world.notifier,
            ao_bin="ao",
            gh_bin="gh",
            stdout=buf,
        )
        self.assertEqual(code, 0)
        text = buf.getvalue()
        self.assertIn("hechos=7", text)
        self.assertIn(
            "[dry_run_ao_send] target=orchestrator project=proj-a "
            "cid=b2b956f1bd2710809b027ec5 "
            "key=f1:proj-a:w-a:2026-11-29T10:48:00Z|f2b:proj-a:pr13:sha-13:passing",
            text,
        )
        self.assertIn("[suppressed_silenced] target=- project=proj-b", text)

    def test_the_preview_never_writes_the_repository_cache(self) -> None:
        cache = self.state_dir / "repos.json"
        self.assertFalse(cache.exists())
        buf = io.StringIO()
        code = main(
            [
                "detect",
                "--state-dir",
                str(self.state_dir),
                "--cache-path",
                str(cache),
                "--json",
            ],
            runner=self.world,
            notifier=self.world.notifier,
            ao_bin="ao",
            gh_bin="gh",
            stdout=buf,
        )
        self.assertEqual(code, 0)
        # The preview really learned the repo (it asked GitHub for it), so a read with
        # a cache would have written it; this one must not.
        self.assertTrue(
            any("owner/repo-1" in " ".join(call) for call in self.world.calls),
            "the preview must still read the project's repositories",
        )
        self.assertFalse(cache.exists(), "a read-only preview never writes the cache")

    def test_the_preview_leaves_a_stale_cache_untouched(self) -> None:
        cache = self.state_dir / "repos.json"
        stale = json.dumps(
            {
                "version": 1,
                "entries": {
                    "proj-a": {"github_repo": "owner/stale", "cached_at": "2020-01-01T00:00:00Z"}
                },
            }
        )
        cache.write_text(stale, encoding="utf-8")
        buf = io.StringIO()
        code = main(
            ["detect", "--state-dir", str(self.state_dir), "--cache-path", str(cache), "--json"],
            runner=self.world,
            notifier=self.world.notifier,
            ao_bin="ao",
            gh_bin="gh",
            stdout=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            cache.read_text(encoding="utf-8"), stale, "the preview never rewrites the cache"
        )

    def test_prev_foto_and_state_dir_are_exclusive(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            main(
                [
                    "detect",
                    "--state-dir",
                    str(self.state_dir),
                    "--prev-foto",
                    str(self.state_dir / "prev.json"),
                ],
                stdout=io.StringIO(),
            )
        self.assertEqual(raised.exception.code, 2)

    def test_a_stored_foto_never_reads_ao(self) -> None:
        foto_path = self.state_dir / "foto.json"
        read = read_foto(
            ao_client(self.world, "ao"),
            machine="gon-pc",
            gh_bin="gh",
            now=lambda: _utc(2026, 11, 29, 10, 50),
        )
        foto_path.write_text(json.dumps(read.foto.to_dict()), encoding="utf-8")
        self.world.calls.clear()
        buf = io.StringIO()
        code = main(
            ["detect", "--foto", str(foto_path), "--state-dir", str(self.state_dir), "--json"],
            runner=self.world,
            notifier=self.world.notifier,
            ao_bin="ao",
            gh_bin="gh",
            stdout=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.world.calls, [], "the preview of a stored Foto reads no AO")

    def test_a_stored_foto_still_previews_with_no_ao_installed(self) -> None:
        # The missing binary is answered at read time, so `build` can still build the
        # client the early phase needs and a stored Foto previews with no `ao` (PR6).
        foto_path = self.state_dir / "foto.json"
        read = read_foto(
            ao_client(self.world, "ao"),
            machine="gon-pc",
            gh_bin="gh",
            now=lambda: _utc(2026, 11, 29, 10, 50),
        )
        foto_path.write_text(json.dumps(read.foto.to_dict()), encoding="utf-8")
        self.world.calls.clear()
        buf = io.StringIO()
        with mock.patch("timbre.tick.resolve_ao_binary", return_value=None):
            code = main(
                ["detect", "--foto", str(foto_path), "--state-dir", str(self.state_dir), "--json"],
                runner=self.world,
                notifier=self.world.notifier,
                stdout=buf,
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["status"], "ok")
        self.assertEqual(self.world.calls, [], "no AO read happens with no `ao` installed")

    def test_a_tick_with_no_ao_reports_the_daemon_offline(self) -> None:
        self.world.calls.clear()
        buf = io.StringIO()
        with mock.patch("timbre.tick.resolve_ao_binary", return_value=None):
            code = main(
                ["tick", "--state-dir", str(self.state_dir), "--json"],
                runner=self.world,
                notifier=self.world.notifier,
                stdout=buf,
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["status"], "daemon_offline")
        self.assertEqual(self.world.calls, [], "the tick reads no AO with no `ao` installed")

    def test_detect_with_the_old_foto_flags_still_runs(self) -> None:
        foto_path = self.state_dir / "foto.json"
        read = read_foto(
            ao_client(self.world, "ao"),
            machine="gon-pc",
            gh_bin="gh",
            now=lambda: _utc(2026, 11, 29, 10, 50),
        )
        foto_path.write_text(json.dumps(read.foto.to_dict()), encoding="utf-8")
        buf = io.StringIO()
        code = main(["detect", "--foto", str(foto_path), "--json"], stdout=buf)
        self.assertEqual(code, 0)
        self.assertIn("hechos", json.loads(buf.getvalue()))

    def test_a_snapshot_with_two_bad_fields_returns_input_error(self) -> None:
        # The old decoder checked every collection before decoding a record, so the
        # malformed `sessions` wins over the null project. The CLI turns that
        # ValueError into `input_error` instead of ending in a traceback.
        foto_path = self.state_dir / "foto.json"
        foto_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "machine": "gon-pc",
                    "ao_version": "0.15.7",
                    "captured_at": "2026-11-29T10:50:00Z",
                    "projects": [None],
                    "sessions": None,
                    "reviews": [],
                    "open_prs": [],
                }
            ),
            encoding="utf-8",
        )
        buf = io.StringIO()
        code = main(["detect", "--foto", str(foto_path), "--json"], stdout=buf)
        self.assertEqual(code, 1)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "input_error")
        self.assertEqual(payload["detail"], "field 'sessions' must be a list")

    def test_detect_reads_the_delivery_memory_of_the_state(self) -> None:
        # The first tick left its delivered facts in `sent_keys`; declaring the F1 of
        # `w-a` delivered makes both commands drop it, because both read the marks.
        ledger = Ledger.load(self.state_dir / "state.json")
        self.assertTrue(
            any(mark.status == "sent" for _, mark in ledger.marks.items()),
            "the first tick left no delivery memory",
        )
        self.assertTrue(all(isinstance(mark, Mark) for _, mark in ledger.marks.items()))

        ledger.marks.record_david(
            "f1:proj-a:w-a:2026-11-29T10:48:00Z", kind="F1_worker_idle", at=_utc(2026, 11, 29, 10, 49)
        )
        ledger.save(self.state_dir / "state.json")

        both = self.assert_same_plan()
        sends = [
            action
            for action in self.events(both["detect"], "dry_run_ao_send")
            if action["kind"] != "F5_stalled_2h"
        ]
        self.assertEqual(
            [(action["fact_key"], action["client_message_id"]) for action in sends],
            [("f2b:proj-a:pr13:sha-13:passing", "b76bc5a1bee35176d8f9e72e")],
        )


class TestDetectReproducesAContractStop(_CliCase):
    """A global command that breaks its contract: the same preview, and never twice."""

    def setUp(self) -> None:
        super().setUp()
        self.world.projects["proj-a"] = WorldProject(id="proj-a")
        self.world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 40)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 40)),
        )
        self.world.faults.append(
            WorldFault(prefix=["project", "ls"], returncode=0, stdout='{"projects": 3}', count=9)
        )

    def test_detect_reproduces_the_contract_preview(self) -> None:
        dry = self._cli(
            ["tick", "--dry-run", "--state-dir", str(self.state_dir), "--json"],
            code=EXIT_CLI_CONTRACT_ERROR,
        )
        detected = self._cli(
            ["detect", "--state-dir", str(self.state_dir), "--json"],
            code=EXIT_CLI_CONTRACT_ERROR,
        )
        self.assertEqual(detected["status"], "cli_contract_error")
        self.assertEqual(detected["actions"], dry["actions"])
        announced = self.events(detected, "dry_run_notify_david")
        self.assertEqual(len(announced), 1)
        self.assertTrue(announced[0]["fact_key"].startswith("cli_drift:"))
        self.assertTrue(announced[0]["fact_key"].endswith(":ao project ls --json"))
        self.assertIn("Contrato roto", announced[0]["text"])

    def test_a_delivered_contract_alert_is_not_announced_again(self) -> None:
        self._cli(
            ["tick", "--state-dir", str(self.state_dir), "--json"],
            code=EXIT_CLI_CONTRACT_ERROR,
        )
        self.assertEqual(len(self.world.telegrams), 1)
        dry = self._cli(
            ["tick", "--dry-run", "--state-dir", str(self.state_dir), "--json"],
            code=EXIT_CLI_CONTRACT_ERROR,
        )
        detected = self._cli(
            ["detect", "--state-dir", str(self.state_dir), "--json"],
            code=EXIT_CLI_CONTRACT_ERROR,
        )
        self.assertEqual(self.events(detected, "dry_run_notify_david"), [])
        self.assertEqual([action["event"] for action in detected["actions"]], ["cli_contract_error"])
        self.assertEqual(detected["actions"], dry["actions"])


class TestDetectReproducesTheEarlyPhase(_CliCase):
    """The alerts that run before AO is read, and a rehearsal that finds AO down."""

    def setUp(self) -> None:
        super().setUp()
        self.world.projects["proj-a"] = WorldProject(id="proj-a")

    def test_detect_reproduces_the_remigration_warning(self) -> None:
        (self.state_dir / "state.json").write_text(
            json.dumps({"version": 1}), encoding="utf-8"
        )

        dry = self.dry_tick()
        detected = self.detect()
        self.assertEqual(detected["actions"], dry["actions"])
        self.assertEqual([action["event"] for action in detected["actions"]], ["remigrated_v1"])
        self.assertTrue(detected["actions"][0]["fact_key"].startswith("remigrated_v1:"))
        self.assertFalse(detected["actions"][0]["notified"])

    def test_detect_exits_like_the_tick_when_ao_is_down(self) -> None:
        # A rehearsal that finds AO down is silent and exits 0, as the scheduled tick
        # is; the standalone detector still exits 2, and says so with its own payload.
        self.world.daemon_offline = True
        dry = self.dry_tick()
        detected = self.detect()
        self.assertEqual(detected["status"], "daemon_offline")
        self.assertEqual(detected["status"], dry["status"])
        self.assertEqual(detected["actions"], dry["actions"])
        self.assertEqual([action["event"] for action in detected["actions"]], ["daemon_offline"])


class TestDetectReproducesTheQuotaNotice(_CliCase):
    """A project entering a provider wait: the one Telegram, with its key."""

    def setUp(self) -> None:
        super().setUp()
        self.world.projects["proj-a"] = WorldProject(id="proj-a")
        self.world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 0)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 0)),
        )
        self.world.sessions["w-a"] = WorldSession(
            id="w-a",
            project_id="proj-a",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 9, 30)),
            updated_at=_stamp(_utc(2026, 11, 29, 9, 31)),
        )
        self.real_tick()
        # The entry notice of that wait still owes its Telegram: a tick cut between the
        # acknowledgment and the send leaves exactly this state.
        ledger = Ledger.load(self.state_dir / "state.json")
        ledger.quota = QuotaBook(
            {
                **ledger.quota.waits,
                "proj-a": QuotaWait(
                    since=_utc(2026, 11, 29, 9, 30),
                    source_session_id="w-a",
                    source_turn_id="turn-q",
                    resume_at=_utc(2026, 11, 29, 12, 0),
                    next_check=_utc(2026, 11, 29, 10, 30),
                    notice_pending=True,
                    kind=ProviderStopKind.QUOTA_WITH_TIME,
                ),
            },
            ledger.quota.answered,
        )
        ledger.save(self.state_dir / "state.json")

    def test_detect_reproduces_the_quota_notice(self) -> None:
        both = self.assert_same_plan()
        notices = self.events(both["detect"], "dry_run_quota_notify_david")
        self.assertEqual(
            [(action["project_id"], action["fact_key"]) for action in notices],
            [("proj-a", "quota_enter:proj-a:turn-q")],
        )
        self.assertEqual(notices[0]["kind"], "quota_wait")
        self.assertIn("proj-a", notices[0]["text"])

    def test_the_human_output_labels_the_quota_notice_as_davids(self) -> None:
        buf = io.StringIO()
        code = main(
            ["detect", "--state-dir", str(self.state_dir)],
            runner=self.world,
            notifier=self.world.notifier,
            ao_bin="ao",
            gh_bin="gh",
            stdout=buf,
        )
        self.assertEqual(code, 0)
        self.assertIn(
            "[dry_run_quota_notify_david] target=david project=proj-a "
            "cid=- key=quota_enter:proj-a:turn-q",
            buf.getvalue(),
        )


class TestDetectReproducesABusyCoordinator(_CliCase):
    """A coordinator that is not idle: the notice waits, and both say so."""

    def setUp(self) -> None:
        super().setUp()
        self.world.projects["proj-a"] = WorldProject(id="proj-a")
        self.world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="active",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 40)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 40)),
        )
        self.world.sessions["w-a"] = WorldSession(
            id="w-a",
            project_id="proj-a",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 20)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 41)),
        )
        self.real_tick()
        # A fresh idle spell: the F1 of the first tick was already delivered.
        self.world.sessions["w-a"].last_activity_at = _stamp(_utc(2026, 11, 29, 10, 48))
        self.world.sessions["w-a"].updated_at = _stamp(_utc(2026, 11, 29, 10, 49))

    def test_detect_reproduces_a_busy_coordinator(self) -> None:
        both = self.assert_same_plan()
        deferred = self.events(both["detect"], "deferred_active")
        self.assertEqual(
            [(action["project_id"], action["kind"]) for action in deferred],
            [("proj-a", "F1_worker_idle"), ("proj-a", "F5_stalled_2h")],
        )
        self.assertEqual(self.events(both["detect"], "dry_run_ao_send"), [])


class TestDetectReproducesAnEscalation(_CliCase):
    """A coordinator that stopped answering: David hears it, and no `ao send` goes out."""

    def setUp(self) -> None:
        super().setUp()
        self.world.projects["proj-a"] = WorldProject(id="proj-a")
        self.world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 40)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 40)),
        )
        self.world.sessions["w-a"] = WorldSession(
            id="w-a",
            project_id="proj-a",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 20)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 41)),
        )
        self.real_tick()
        # A fresh idle spell, and two notices already unanswered: the next one escalates.
        self.world.sessions["w-a"].last_activity_at = _stamp(_utc(2026, 11, 29, 10, 48))
        self.world.sessions["w-a"].updated_at = _stamp(_utc(2026, 11, 29, 10, 49))
        atomic_write_json(
            self.state_dir / "state.json",
            {**json.loads((self.state_dir / "state.json").read_text(encoding="utf-8")),
             "unanswered_streak": {"proj-a": 2}},
        )

    def test_detect_reproduces_an_escalation(self) -> None:
        both = self.assert_same_plan()
        escalated = self.events(both["detect"], "dry_run_escalated_unresponsive")
        self.assertEqual(
            [(action["project_id"], action["reason"]) for action in escalated],
            [("proj-a", "orch_unresponsive_2_alerts")],
            "one escalation per project and tick (B4), in the rehearsal as in the tick",
        )
        suppressed = self.events(both["detect"], "suppressed_silenced")
        self.assertEqual(
            [(action["project_id"], action["kind"]) for action in suppressed],
            [("proj-a", "F5_stalled_2h"), ("proj-a", "F5_stalled_2h")],
            "the notices left behind wait like any silenced fact, in both modes",
        )
        self.assertEqual(self.events(both["detect"], "dry_run_ao_send"), [])


class TestBothCommandsRunTheSameTick(_CliCase):
    """`tick --dry-run` and `detect --state-dir` run one shared `TickEnv.run`."""

    def setUp(self) -> None:
        super().setUp()
        self.world.projects["proj-a"] = WorldProject(id="proj-a")
        self.world.sessions["orch-a"] = WorldSession(
            id="orch-a",
            project_id="proj-a",
            role="orchestrator",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 40)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 40)),
        )
        self.world.sessions["w-a"] = WorldSession(
            id="w-a",
            project_id="proj-a",
            role="worker",
            activity="idle",
            last_activity_at=_stamp(_utc(2026, 11, 29, 10, 20)),
            updated_at=_stamp(_utc(2026, 11, 29, 10, 41)),
        )

    def test_both_commands_run_tick_env_run_once(self) -> None:
        seen: list[bool] = []
        real_run = TickEnv.run

        def counting_run(env: TickEnv, **kwargs: object) -> object:
            seen.append(env.config.dry_run)
            return real_run(env, **kwargs)

        before = sorted(path.name for path in self.state_dir.iterdir())
        with mock.patch.object(TickEnv, "run", counting_run):
            dry = self.dry_tick()
            detected = self.detect()
        after = sorted(path.name for path in self.state_dir.iterdir())

        self.assertEqual(seen, [True, True], "each command runs the shared operation once")
        self.assertEqual(before, after, "both are rehearsals: neither writes a file")
        self.assertEqual(detected["status"], dry["status"])
        self.assertEqual(detected["hechos_count"], dry["hechos_count"])
        self.assertEqual(detected["actions"], dry["actions"])

    def test_a_corrupt_state_stops_both_the_same_way(self) -> None:
        corrupt = self.state_dir / "state.json"
        corrupt.write_text("{truncated", encoding="utf-8")

        dry = self._cli(
            ["tick", "--dry-run", "--state-dir", str(self.state_dir), "--json"], code=5
        )
        detected = self._cli(
            ["detect", "--state-dir", str(self.state_dir), "--json"], code=5
        )
        self.assertEqual(dry["status"], "state_error")
        self.assertEqual(detected["status"], "state_error")
        self.assertEqual(detected["path"], str(corrupt))
        self.assertEqual(corrupt.read_text(encoding="utf-8"), "{truncated")

    def test_a_stored_foto_remigrates_with_its_own_machine_and_never_reads_ao(self) -> None:
        (self.state_dir / "state.json").write_text(
            json.dumps({"version": 1}), encoding="utf-8"
        )
        foto_path = self.state_dir / "foto.json"
        read = read_foto(
            ao_client(self.world, "ao"),
            machine="gon-pc",
            gh_bin="gh",
            now=lambda: _utc(2026, 11, 29, 10, 50),
        )
        foto_path.write_text(json.dumps(read.foto.to_dict()), encoding="utf-8")
        self.world.calls.clear()

        with mock.patch.object(
            AoClient,
            "default_provider",
            side_effect=AssertionError("a stored Foto must not look up the provider"),
        ):
            detected = self._cli(
                ["detect", "--foto", str(foto_path), "--state-dir", str(self.state_dir), "--json"]
            )

        self.assertEqual(self.world.calls, [], "the preview of a stored Foto reads no AO")
        remigrated = self.events(detected, "remigrated_v1")
        self.assertEqual(len(remigrated), 1)
        self.assertEqual(remigrated[0]["machine"], "gon-pc")
        self.assertFalse((self.state_dir / "repo_cache.json").exists())


if __name__ == "__main__":
    unittest.main()
