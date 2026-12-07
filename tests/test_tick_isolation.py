"""B1 and B2 (plan §3.4, §6.2): one unreadable session isolates its project, not the tick.

The world is the one of `docs/plans/2026-11-29-rediseno/evidencia/b1_b2_b3.py`: two
projects, `alpha` and `beta`, each with a coordinator and a worker, and the same
cases B to F (an unknown role, a missing `activity`, a `review ls` or `session get`
that fails, one Telegram per vanished worker). Each test goes through a public entry
point (`read_foto` or `run_tick`) and asserts literal values.
"""

from __future__ import annotations

from datetime import (
    datetime,
    timedelta,
    timezone,
)
import json
from pathlib import Path
import tempfile
import unittest

from timbre import (
    CmdResult,
    NotifyResult,
    TickConfig,
    read_foto,
    run_tick,
)
from timbre.lector import ao_client
from timbre.models import (
    DaemonOffline,
    FotoOk,
)
from timbre.store import SilenceStore

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
MACHINE = "mac.lan"
EMPTY_GET = json.dumps({"transcript": {"entries": [], "turns": [], "hasMoreBefore": False}})
# A live idle worker whose last turn failed without a reply: F10's episode.
DEAD_GET = json.dumps(
    {
        "transcript": {
            "order": "oldest_first",
            "turns": [
                {
                    "id": "turn-dead",
                    "state": "failed",
                    "requestedAt": "2026-11-29T11:20:00Z",
                    "startedAt": "2026-11-29T11:20:00Z",
                    "completedAt": "2026-11-29T11:30:00Z",
                    "errorMessage": "Internal error: OpenCode server is unavailable",
                }
            ],
            "entries": [
                {
                    "turnId": "turn-dead",
                    "createdAt": "2026-11-29T11:20:00Z",
                    "role": "user",
                },
                {
                    "turnId": "turn-dead",
                    "createdAt": "2026-11-29T11:30:00Z",
                    "kind": "activity",
                    "activityKind": "reasoning",
                },
            ],
        }
    }
)
REVIEW_TEMPLATE_DRIFT = "cli_drift:mac.lan:0.15.7:ao review ls <session> --json"


def sess(sid: str, pid: str, role: str, **kw: object) -> dict[str, object]:
    """A `session ls` item: the coordinator moved at 11:00, the worker went idle at 11:30."""
    last = "2026-11-29T11:30:00Z" if role == "worker" else "2026-11-29T11:00:00Z"
    item: dict[str, object] = {
        "id": sid, "projectId": pid, "role": role, "status": "working", "activity": "idle",
        "lastActivityAt": last, "updatedAt": last, "isTerminated": False, "prs": [],
    }
    item.update(kw)
    return item


def base_sessions(*projects: str) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for pid in projects:
        out += [sess(f"{pid}-orch", pid, "orchestrator"), sess(f"{pid}-1", pid, "worker")]
    return out


class World:
    """`make_runner` of the evidence script, plus `ao send` and faults by argv prefix."""

    def __init__(self, sessions: list[dict[str, object]], projects: tuple[str, ...] = ("alpha", "beta")):
        self.sessions = sessions
        self.projects = projects
        self.faults: dict[tuple[str, ...], CmdResult] = {}
        self.calls: list[list[str]] = []
        self.sends: list[str] = []  # the coordinator each `ao send` went to
        self.transcripts: dict[str, str] = {}

    def fail(self, *prefix: str, rc: int = 1, stderr: str = "") -> None:
        self.faults[tuple(prefix)] = CmdResult(rc, "", stderr)

    def __call__(self, argv: list[str], timeout: float) -> CmdResult:
        a = list(argv[1:])
        self.calls.append(a)
        for prefix, result in self.faults.items():
            if tuple(a[: len(prefix)]) == prefix:
                return result
        if a == ["status", "--json"]:
            return CmdResult(0, json.dumps({"state": "ready"}), "")
        if a == ["--version"]:
            return CmdResult(0, "ao 0.15.7", "")
        if a == ["project", "ls", "--json"]:
            return CmdResult(0, json.dumps({"projects": [{"id": p} for p in self.projects]}), "")
        if a[:2] == ["project", "get"]:
            return CmdResult(0, json.dumps({"project": {"id": a[2], "repo": None}}), "")
        if a[:2] == ["session", "ls"]:
            return CmdResult(0, json.dumps({"data": self.sessions}), "")
        if a[:2] == ["session", "get"]:
            return CmdResult(0, self.transcripts.get(a[2], EMPTY_GET), "")
        if a[:2] == ["review", "ls"]:
            return CmdResult(0, json.dumps({"reviews": []}), "")
        if a[:1] == ["send"]:
            self.sends.append(a[a.index("--session") + 1])
            return CmdResult(0, "{}", "")
        return CmdResult(1, "", "unexpected " + " ".join(a))


class Telegram:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def __call__(self, text: str) -> NotifyResult:
        self.texts.append(text)
        return NotifyResult(ok=True, detail="ok")


def tick(state_dir: Path, world: World, telegram: Telegram, at: datetime, *,
         config: TickConfig | None = None):
    return run_tick(state_dir=state_dir, machine=MACHINE, runner=world, notifier=telegram,
                    ao_bin="ao", gh_bin="gh", config=config or TickConfig(), now=lambda: at)


def state_of(state_dir: Path) -> dict[str, object]:
    return json.loads((state_dir / "state.json").read_text(encoding="utf-8"))


class TestTickIsolation(unittest.TestCase):
    def test_unknown_role_is_ignored_and_both_projects_are_read(self) -> None:
        # Case B: a `reviewer` in beta used to stop the read of every project.
        world = World(base_sessions("alpha", "beta") + [sess("beta-r", "beta", "reviewer")])
        outcome = read_foto(ao_client(world, "ao"), gh_bin="gh", now=lambda: NOW)
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        self.assertEqual([s.id for s in outcome.foto.sessions],
                         ["alpha-orch", "alpha-1", "beta-orch", "beta-1"])
        self.assertEqual(
            [(g.scope.value, g.command, g.fault, g.project_ids, g.session_id) for g in outcome.foto.gaps],
            [("item", "ao session ls -a --include-terminated --json role=reviewer", "contract",
              ("beta",), "beta-r")],
        )
        self.assertEqual(outcome.foto.unread_projects(), frozenset())
        self.assertEqual(sorted(a[2] for a in world.calls if a[:2] == ["review", "ls"]),
                         ["alpha-1", "beta-1"])

    def test_missing_activity_degrades_to_unknown(self) -> None:
        # Case C: an item without `activity` reads as "unknown" (AGENTS invariant).
        no_activity = sess("beta-2", "beta", "worker")
        del no_activity["activity"]
        outcome = read_foto(
            ao_client(World(base_sessions("alpha", "beta") + [no_activity]), "ao"),
            gh_bin="gh",
            now=lambda: NOW,
        )
        self.assertIsInstance(outcome, FotoOk)
        assert isinstance(outcome, FotoOk)
        beta_2 = next(s for s in outcome.foto.sessions if s.id == "beta-2")
        self.assertEqual((beta_2.activity, beta_2.activity_detail), ("unknown", None))
        self.assertEqual(outcome.foto.gaps, ())

    def test_a_vanished_worker_skips_only_its_project(self) -> None:
        # Case D: `review ls beta-1` says the session is gone (MISSING). alpha still
        # gets its F1; beta is not processed and nobody gets a Telegram.
        world = World(base_sessions("alpha", "beta"))
        world.fail("review", "ls", "beta-1", stderr="session beta-1 not found")
        telegram = Telegram()
        with tempfile.TemporaryDirectory() as td:
            report = tick(Path(td), world, telegram, NOW)
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.sends, ["alpha-orch"])
            self.assertEqual(telegram.texts, [])
            sent = state_of(Path(td))["sent_keys"]
            self.assertEqual(sent["f1:alpha:alpha-1:2026-11-29T11:30:00Z"]["status"], "sent")
            self.assertNotIn("f1:beta:beta-1:2026-11-29T11:30:00Z", sent)

    def test_a_failed_session_get_skips_only_its_project(self) -> None:
        # Case E: `session get beta-1` fails. Its project waits; alpha is processed.
        world = World(base_sessions("alpha", "beta"))
        world.fail("session", "get", "beta-1", stderr="session beta-1 not found")
        telegram = Telegram()
        with tempfile.TemporaryDirectory() as td:
            report = tick(Path(td), world, telegram, NOW)
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.sends, ["alpha-orch"])
            self.assertEqual(telegram.texts, [])
            saved = json.loads((Path(td) / "state.json").read_text(encoding="utf-8"))
            # The session whose read failed stays known in the baseline, so reading it
            # again is not a new worker.
            self.assertTrue(
                {("alpha", "alpha-1"), ("beta", "beta-1")}
                <= {tuple(pair) for pair in saved["baseline"]["sessions"]}
            )
            world.sends.clear()
            second = tick(Path(td), world, telegram, NOW)
            self.assertEqual(second.status, "ok")
            self.assertEqual(world.sends, [])

    def test_drift_alert_sounds_once_per_template_not_per_session(self) -> None:
        # Case F: today one vanished worker per tick is one Telegram each. A vanished
        # session is not drift: no Telegram. A real drift on the same command in two
        # sessions over two ticks is one Telegram, keyed by the template.
        for stderr, expected in (
            ("session {sid} not found", 0),
            ("Error: unknown flag: --json", 1),
        ):
            with self.subTest(stderr=stderr), tempfile.TemporaryDirectory() as td:
                telegram = Telegram()
                for minute, sid in enumerate(("beta-1", "alpha-1")):
                    world = World(base_sessions("alpha", "beta"))
                    world.fail("review", "ls", sid, stderr=stderr.format(sid=sid))
                    report = tick(Path(td), world, telegram, NOW + timedelta(minutes=minute))
                    self.assertEqual(report.status, "ok")
                self.assertEqual(len(telegram.texts), expected)
                drift_keys = [k for k in state_of(Path(td))["sent_keys"] if k.startswith("cli_drift:")]
                self.assertEqual(drift_keys, [REVIEW_TEMPLATE_DRIFT] * expected)

    def test_a_session_that_reads_again_is_not_announced_as_new(self) -> None:
        # beta-1 is known; for one tick its item cannot be read (beta has a gap), then
        # it reads again. It must not come back as a new worker (F9).
        broken = sess("beta-1", "beta", "worker", updatedAt="yesterday")
        with tempfile.TemporaryDirectory() as td:
            telegram = Telegram()
            world = World(base_sessions("alpha", "beta"))
            self.assertEqual(tick(Path(td), world, telegram, NOW).status, "ok")
            world.sessions = base_sessions("alpha") + [sess("beta-orch", "beta", "orchestrator"), broken]
            world.sends.clear()
            self.assertEqual(tick(Path(td), world, telegram, NOW + timedelta(minutes=1)).status, "ok")
            world.sessions = base_sessions("alpha", "beta")
            self.assertEqual(tick(Path(td), world, telegram, NOW + timedelta(minutes=2)).status, "ok")
            self.assertEqual(world.sends, [])
            self.assertNotIn("f9:beta:beta-1", state_of(Path(td))["sent_keys"])

    def test_a_known_session_with_an_unreadable_id_is_not_announced_as_new(self) -> None:
        # Same as above, but the broken item has a readable projectId and no readable id,
        # so no gap can name the session: the project's gap alone keeps it known.
        broken = sess("beta-1", "beta", "worker")
        broken["id"] = ""
        with tempfile.TemporaryDirectory() as td:
            telegram = Telegram()
            world = World(base_sessions("alpha", "beta"))
            self.assertEqual(tick(Path(td), world, telegram, NOW).status, "ok")
            world.sessions = base_sessions("alpha") + [sess("beta-orch", "beta", "orchestrator"), broken]
            world.sends.clear()
            self.assertEqual(tick(Path(td), world, telegram, NOW + timedelta(minutes=1)).status, "ok")
            world.sessions = base_sessions("alpha", "beta")
            self.assertEqual(tick(Path(td), world, telegram, NOW + timedelta(minutes=2)).status, "ok")
            self.assertEqual(world.sends, [])
            self.assertNotIn("f9:beta:beta-1", state_of(Path(td))["sent_keys"])

    def test_three_transient_items_stop_the_tick_as_offline(self) -> None:
        # Two slow items are two gaps; the third in the same tick means AO is hung.
        timeout = "command timed out after 10.0s"
        with tempfile.TemporaryDirectory() as td:
            world = World(base_sessions("alpha", "beta", "gamma"), projects=("alpha", "beta", "gamma"))
            world.fail("review", "ls", "beta-1", rc=124, stderr=timeout)
            world.fail("review", "ls", "gamma-1", rc=124, stderr=timeout)
            report = tick(Path(td), world, Telegram(), NOW)
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.sends, ["alpha-orch"])

            world.fail("review", "ls", "alpha-1", rc=124, stderr=timeout)
            report = tick(Path(td), world, Telegram(), NOW + timedelta(minutes=1))
            self.assertEqual(report.status, "daemon_offline")
        outcome = read_foto(ao_client(world, "ao"), gh_bin="gh", now=lambda: NOW)
        self.assertEqual(outcome, DaemonOffline(reason=f"{timeout} (3 transient item reads this tick)"))

    def test_a_project_blind_for_10_minutes_sounds_once_per_episode(self) -> None:
        world = World(base_sessions("alpha", "beta"))
        telegram = Telegram()
        with tempfile.TemporaryDirectory() as td:
            world.fail("review", "ls", "beta-1", stderr="HTTP 403: Forbidden")
            for minute in range(13):
                tick(Path(td), world, telegram, NOW + timedelta(minutes=minute))
                if minute == 9:
                    self.assertEqual(telegram.texts, [])
            self.assertEqual(
                telegram.texts,
                [
                    "Timbre en MacBook Pro, proyecto beta.\n"
                    "Timbre no puede revisar este proyecto desde las 12:00 UTC; los demás "
                    "proyectos siguen revisándose.\n"
                    "Motivo: Agent Orchestrator rechazó la lectura por permisos. Sesión: beta-1.\n"
                    "Si sigue así, revisa Agent Orchestrator en MacBook Pro."
                ],
            )
            self.assertEqual(state_of(Path(td))["unreadable_since"], {"beta": "2026-11-29T12:00:00Z"})

            world.faults.clear()  # read whole once: the episode ends
            tick(Path(td), world, telegram, NOW + timedelta(minutes=13))
            self.assertNotIn("unreadable_since", state_of(Path(td)))

            world.fail("review", "ls", "beta-1", stderr="HTTP 403: Forbidden")
            for minute in range(14, 25):
                tick(Path(td), world, telegram, NOW + timedelta(minutes=minute))
            self.assertEqual(len(telegram.texts), 2)
            self.assertIn("desde las 12:14 UTC", telegram.texts[1])
            unreadable = sorted(k for k in state_of(Path(td))["sent_keys"] if k.startswith("unreadable:"))
            self.assertEqual(unreadable, ["unreadable:mac.lan:beta:2026-11-29T12:00:00Z",
                                          "unreadable:mac.lan:beta:2026-11-29T12:14:00Z"])

    def test_a_silenced_unreadable_project_keeps_its_key_in_the_event(self) -> None:
        # P2: the fact still says which episode it is, even when the silence holds it.
        world = World(base_sessions("alpha", "beta"))
        world.fail("review", "ls", "beta-1", stderr="HTTP 403: Forbidden")
        telegram = Telegram()
        with tempfile.TemporaryDirectory() as td:
            silence = SilenceStore.load(Path(td) / "silence.json")
            silence.add("beta", "manual", NOW)
            silence.save(Path(td) / "silence.json")
            held = []
            for minute in range(11):
                report = tick(Path(td), world, telegram, NOW + timedelta(minutes=minute))
                held += [
                    a for a in report.actions
                    if a["event"] == "suppressed_silenced" and a.get("kind") == "project_unreadable"
                ]
            self.assertEqual(telegram.texts, [])
            self.assertEqual(
                [(a["project_id"], a["fact_key"]) for a in held],
                [("beta", "unreadable:mac.lan:beta:2026-11-29T12:00:00Z")],
            )

    def test_a_second_project_in_an_already_reported_drift_still_sounds_unreadable(self) -> None:
        # P1-1: the drift of this template already sounded (for another project), so
        # the drift stays quiet; beta, unread for 11 ticks, still sounds exactly once.
        world = World(base_sessions("alpha", "beta"))
        world.fail("review", "ls", "beta-1", stderr="Error: unknown flag: --json")
        telegram = Telegram()
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "state.json").write_text(json.dumps({"version": 2, "sent_keys": {
                REVIEW_TEMPLATE_DRIFT: {"status": "sent", "updated_at": "2026-11-27T12:00:00Z",
                                        "target": "david", "kind": "cli_contract_error"},
            }}), encoding="utf-8")
            for minute in range(11):
                self.assertEqual(tick(Path(td), world, telegram, NOW + timedelta(minutes=minute)).status, "ok")
            self.assertEqual(len(telegram.texts), 1)
            self.assertIn("Motivo: Agent Orchestrator devolvió una respuesta que Timbre no entiende. "
                          "Sesión: beta-1.", telegram.texts[0])
            sent = state_of(Path(td))["sent_keys"]
            self.assertEqual(sorted(k for k in sent if sent[k].get("target") == "david"),
                             [REVIEW_TEMPLATE_DRIFT, "unreadable:mac.lan:beta:2026-11-29T12:00:00Z"])


class TestADeadWorkerIsIsolated(unittest.TestCase):
    """F10 obeys the same project isolation as every other fact."""

    def _dead_world(self, **overrides: object) -> World:
        world = World(base_sessions("alpha"), projects=("alpha",))
        world.transcripts["alpha-1"] = DEAD_GET
        for name, value in overrides.items():
            setattr(world, name, value)
        return world

    def test_a_dead_worker_in_an_unread_project_waits_for_the_next_tick(self) -> None:
        world = self._dead_world()
        world.fail("session", "get", "alpha-1", stderr="session alpha-1 not found")
        telegram = Telegram()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            report = tick(state_dir, world, telegram, NOW)
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.sends, [])
            self.assertEqual(telegram.texts, [])
            self.assertNotIn("f10:alpha:alpha-1:turn-dead", state_of(state_dir).get("sent_keys", {}))
            world.faults.clear()
            self.assertEqual(tick(state_dir, world, telegram, NOW).status, "ok")
            self.assertEqual(world.sends, ["alpha-orch"])

    def test_a_dead_worker_under_a_quota_wait_is_held(self) -> None:
        world = self._dead_world()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            (state_dir / "state.json").write_text(
                json.dumps({"version": 2, "quota_wait": {"alpha": {
                    "since": "2026-11-29T11:20:00Z",
                    "source_session_id": "alpha-1",
                    "source_turn_id": "turn-dead",
                    "resume_at": "2026-11-29T18:00:00Z",
                    "next_check": "2026-11-29T12:15:00Z",
                    "kind": "quota_with_time",
                }}}),
                encoding="utf-8",
            )
            report = tick(state_dir, world, Telegram(), NOW)
            self.assertEqual(report.status, "ok")
            self.assertEqual(world.sends, [])
            self.assertNotIn("f10:alpha:alpha-1:turn-dead", state_of(state_dir).get("sent_keys", {}))

    def test_a_dead_worker_in_a_silenced_project_waits(self) -> None:
        world = self._dead_world()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            silence = SilenceStore()
            silence.add("alpha", "prueba", NOW)
            silence.save(state_dir / "silence.json")
            tick(state_dir, world, Telegram(), NOW)
            self.assertEqual(world.sends, [])

    def test_a_dead_worker_waits_for_a_busy_coordinator(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            busy = World(
                [
                    sess("alpha-orch", "alpha", "orchestrator", activity="active"),
                    sess("alpha-1", "alpha", "worker"),
                ],
                projects=("alpha",),
            )
            busy.transcripts["alpha-1"] = DEAD_GET
            tick(state_dir, busy, Telegram(), NOW)
            self.assertEqual(busy.sends, [])
            idle = self._dead_world()
            tick(state_dir, idle, Telegram(), NOW)
            self.assertEqual(idle.sends, ["alpha-orch"])

    def test_a_dead_worker_outside_only_project_waits(self) -> None:
        world = self._dead_world()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            tick(
                state_dir,
                world,
                Telegram(),
                NOW,
                config=TickConfig(only_projects=frozenset({"beta"})),
            )
            self.assertEqual(world.sends, [])
            self.assertNotIn("f10:alpha:alpha-1:turn-dead", state_of(state_dir).get("sent_keys", {}))

    def test_a_dead_worker_waits_for_ao_to_come_back(self) -> None:
        world = self._dead_world()
        world.fail("status", "--json", rc=1, stderr="connection refused: daemon is not running")
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            self.assertEqual(tick(state_dir, world, Telegram(), NOW).status, "daemon_offline")
            self.assertEqual(world.sends, [])
            world.faults.clear()
            self.assertEqual(tick(state_dir, world, Telegram(), NOW).status, "ok")
            self.assertEqual(world.sends, ["alpha-orch"])


class TestDriftKeys(unittest.TestCase):
    def test_a_global_drift_keeps_the_key_it_always_had(self) -> None:
        # B2 must not resend a drift already delivered: a global command's key is the
        # one it always was, and a broken `session ls` item shares it (it has no ids).
        session_ls = "cli_drift:mac.lan:0.15.7:ao session ls -a --include-terminated --json"
        with tempfile.TemporaryDirectory() as td:
            world = World(base_sessions("alpha", "beta"))
            world.faults[("session", "ls")] = CmdResult(0, json.dumps({"data": "nope"}), "")
            report = tick(Path(td), world, Telegram(), NOW)
            self.assertEqual(report.status, "cli_contract_error")
            self.assertEqual(list(state_of(Path(td))["sent_keys"]), [session_ls])
        with tempfile.TemporaryDirectory() as td:
            world = World(base_sessions("alpha") + [sess("beta-1", "beta", "worker", isTerminated="no")])
            telegram = Telegram()
            self.assertEqual(tick(Path(td), world, telegram, NOW).status, "ok")
            self.assertEqual(len(telegram.texts), 1)
            self.assertIn(session_ls, state_of(Path(td))["sent_keys"])


CLOSED_GET = json.dumps(
    {
        "transcript": {
            "order": "oldest_first",
            "turns": [
                {
                    "id": "turn-close",
                    "state": "completed",
                    "requestedAt": "2026-11-29T11:35:00Z",
                    "startedAt": "2026-11-29T11:35:00Z",
                    "completedAt": "2026-11-29T11:40:00Z",
                }
            ],
            "entries": [
                {
                    "id": "id-close",
                    "kind": "message",
                    "role": "assistant",
                    "origin": "provider",
                    "streaming": False,
                    "createdAt": "2026-11-29T11:39:00Z",
                    "sequence": 10,
                    "turnId": "turn-close",
                    "text": "CIERRE_ENCARGO: Todo desplegado.",
                }
            ],
        }
    }
)


class TestAClosedProjectIsIsolated(unittest.TestCase):
    """F11 obeys the same project isolation, offline stop and --only-project scope."""

    def _closed_world(self) -> World:
        world = World(
            [
                sess("alpha-orch", "alpha", "orchestrator", lastActivityAt="2026-11-29T11:40:00Z", updatedAt="2026-11-29T11:40:00Z"),
                sess("alpha-1", "alpha", "worker", lastActivityAt="2026-11-29T11:30:00Z", updatedAt="2026-11-29T11:30:00Z"),
            ],
            projects=("alpha",),
        )
        world.transcripts["alpha-orch"] = CLOSED_GET
        return world

    def test_a_failed_orchestrator_transcript_read_skips_the_project(self) -> None:
        for rc, stderr in (
            (124, "command timed out after 10.0s"),
            (1, "HTTP 403: Forbidden"),
        ):
            with self.subTest(stderr=stderr), tempfile.TemporaryDirectory() as td:
                state_dir = Path(td)
                world = self._closed_world()
                world.fail("session", "get", "alpha-orch", rc=rc, stderr=stderr)
                telegram = Telegram()
                report = tick(state_dir, world, telegram, NOW)
                self.assertEqual(report.status, "ok")
                self.assertEqual(telegram.texts, [])
                self.assertEqual(world.sends, [])
                self.assertNotIn("f11:alpha:alpha-orch:id-close", state_of(state_dir).get("sent_keys", {}))
                world.faults.clear()
                self.assertEqual(tick(state_dir, world, telegram, NOW).status, "ok")
                self.assertEqual(len(telegram.texts), 1)
                self.assertIn("Encargo cerrado.", telegram.texts[0])

    def test_closure_waits_cleanly_when_daemon_is_offline(self) -> None:
        world = self._closed_world()
        world.fail("status", "--json", rc=1, stderr="connection refused: daemon is not running")
        telegram = Telegram()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            self.assertEqual(tick(state_dir, world, telegram, NOW).status, "daemon_offline")
            self.assertEqual(telegram.texts, [])
            world.faults.clear()
            self.assertEqual(tick(state_dir, world, telegram, NOW).status, "ok")
            self.assertEqual(len(telegram.texts), 1)
            self.assertIn("Encargo cerrado.", telegram.texts[0])

    def test_closure_outside_only_project_is_untouched(self) -> None:
        world = self._closed_world()
        telegram = Telegram()
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            report = tick(
                state_dir,
                world,
                telegram,
                NOW,
                config=TickConfig(only_projects=frozenset({"beta"})),
            )
            self.assertEqual(report.status, "ok")
            self.assertEqual(telegram.texts, [])
            self.assertNotIn("f11:alpha:alpha-orch:id-close", state_of(state_dir).get("sent_keys", {}))


if __name__ == "__main__":
    unittest.main()
