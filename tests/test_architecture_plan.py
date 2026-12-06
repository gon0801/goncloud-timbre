"""Architecture lints for PR7: the plan is typed and the rehearsal flag is gone.

`decide` builds one of five notice actions; `delivery` executes it without asking
whether the tick is a rehearsal and without `isinstance` on a union. These lints read
the source with `ast` so a copy that sneaks back fails with the file and line. They
live in their own file to keep every test module under the 1000-line cap.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import timbre.tick as tick_mod
from timbre.cli import main
from timbre.tick import TickEnv, run_tick

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "timbre"

TESTS_DIR = ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from support.timbre_fixtures import FakeAoWorld, FakeNotifier, _make_ao_session_json  # noqa: E402


def _utc(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 22, hour, minute, tzinfo=timezone.utc)


def _idle_world() -> tuple[FakeAoWorld, datetime]:
    t_orch = _utc(10, 0)
    t_tick = _utc(10, 5)
    world = FakeAoWorld(
        sessions=[
            _make_ao_session_json(
                session_id="orch-a",
                project_id="proj-a",
                role="orchestrator",
                activity="idle",
                last_activity_at=t_orch,
            ),
            _make_ao_session_json(
                session_id="w-1",
                project_id="proj-a",
                role="worker",
                activity="idle",
                last_activity_at=t_orch + timedelta(minutes=2),
            ),
        ]
    )
    return world, t_tick


def _capture_execute(call) -> tuple[object, object]:
    captured: list[object] = []
    real_execute = tick_mod.execute

    def spy(plan, *args, **kwargs):
        captured.append(plan)
        return real_execute(plan, *args, **kwargs)

    with mock.patch.object(tick_mod, "execute", spy):
        result = call()
    return result, captured[0]


def rehearses_offenders(root: Path = PACKAGE) -> list[str]:
    """Every definition or read of a `rehearses` attribute in the package."""
    found: list[tuple[str, int, str]] = []
    for path in sorted(root.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            name: str | None = None
            if isinstance(node, ast.Attribute) and node.attr == "rehearses":
                name = "rehearses"
            elif isinstance(node, ast.Name) and node.id == "rehearses":
                name = "rehearses"
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id == "rehearses":
                    name = "rehearses"
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "rehearses":
                        name = "rehearses"
            if name is not None:
                found.append((f"timbre/{path.name}", node.lineno, name))
    return [
        f"{where}:{line}:{name}"
        for where, line, name in sorted(set(found))
    ]


class TestNoRehearsalFlagOutsideTheOutlet(unittest.TestCase):
    def test_no_module_asks_whether_the_tick_rehearses(self) -> None:
        self.assertEqual(
            rehearses_offenders(),
            [],
            "the outlet carries each action's real-vs-rehearsal behaviour; nobody asks a flag",
        )

    def test_the_lint_catches_a_read_and_a_definition(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "outlets.py").write_text(
                "class Outlet:\n"
                "    rehearses: bool\n",
                encoding="utf-8",
            )
            (pkg / "delivery.py").write_text(
                "if outlet.rehearses:\n"
                "    pass\n",
                encoding="utf-8",
            )
            self.assertEqual(
                rehearses_offenders(pkg),
                [
                    "timbre/delivery.py:1:rehearses",
                    "timbre/outlets.py:2:rehearses",
                ],
            )


PLAN_UNION_TYPES = frozenset({"DavidAlert", "PlannedNotice"})


def union_isinstance_offenders(root: Path = PACKAGE) -> list[str]:
    """`isinstance(..., DavidAlert)` or `isinstance(..., PlannedNotice)` in delivery."""
    path = root / "delivery.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Name) and func.id == "isinstance"):
            continue
        if len(node.args) < 2:
            continue
        second = node.args[1]
        name = second.id if isinstance(second, ast.Name) else None
        if name in PLAN_UNION_TYPES:
            found.append(f"timbre/delivery.py:{node.lineno}:{name}")
    return sorted(found, key=lambda item: int(item.rsplit(":", 2)[1]))


class TestDeliveryDispatchesTypedActions(unittest.TestCase):
    def test_delivery_never_isinstance_checks_the_old_union(self) -> None:
        self.assertEqual(
            union_isinstance_offenders(),
            [],
            "dispatch the five actions with `match`, not with isinstance",
        )

    def test_the_lint_catches_an_isinstance_on_the_union(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "delivery.py").write_text(
                "if isinstance(item, DavidAlert):\n"
                "    pass\n"
                "elif isinstance(item, PlannedNotice):\n"
                "    pass\n",
                encoding="utf-8",
            )
            self.assertEqual(
                union_isinstance_offenders(pkg),
                [
                    "timbre/delivery.py:1:DavidAlert",
                    "timbre/delivery.py:3:PlannedNotice",
                ],
            )


def _class_node(root: Path, name: str) -> ast.ClassDef | None:
    for filename in ("plan.py", "decide.py"):
        path = root / filename
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == name:
                return node
    return None


def notice_target_annotation(root: Path = PACKAGE) -> str | None:
    """The return annotation of `Notice.target`, as source text."""
    notice = _class_node(root, "Notice")
    if notice is None:
        return None
    for node in notice.body:
        if isinstance(node, ast.FunctionDef) and node.name == "target":
            return ast.unparse(node.returns) if node.returns is not None else None
    return None


def plan_notices_annotation(root: Path = PACKAGE) -> str | None:
    """The annotation of the `notices` field of `Plan`, as source text."""
    plan = _class_node(root, "Plan")
    if plan is None:
        return None
    for node in plan.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "notices"
        ):
            return ast.unparse(node.annotation)
    return None


class TestNoticeTypesAreExplicit(unittest.TestCase):
    def test_notice_target_is_a_fact_target_not_any(self) -> None:
        self.assertEqual(
            notice_target_annotation(),
            "FactTarget",
            "Notice.target is Literal['orchestrator', 'david']; never Any",
        )

    def test_plan_notices_hold_the_action_union(self) -> None:
        self.assertEqual(
            plan_notices_annotation(),
            "tuple[NoticeAction, ...]",
            "Plan.notices carries the five discriminated actions, not PlannedNotice | DavidAlert",
        )

    def test_the_lint_catches_an_any_target_and_the_old_union(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "timbre"
            pkg.mkdir()
            (pkg / "decide.py").write_text(
                "class Notice:\n"
                "    @property\n"
                "    def target(self) -> Any:\n"
                "        return self.lead.target\n"
                "\n"
                "class Plan:\n"
                "    notices: tuple[PlannedNotice | DavidAlert, ...]\n",
                encoding="utf-8",
            )
            self.assertEqual(notice_target_annotation(pkg), "Any")
            self.assertEqual(
                plan_notices_annotation(pkg), "tuple[PlannedNotice | DavidAlert, ...]"
            )


class TestTheTickBuildsTypedPlanActions(unittest.TestCase):
    """A real `run_tick`, `tick --dry-run` and `detect --state-dir` build typed actions."""

    def _assert_typed(self, plan) -> None:
        from timbre.plan import SendNoticeAction

        self.assertTrue(
            any(isinstance(action, SendNoticeAction) for action in plan.notices),
            f"the plan carried {[type(a).__name__ for a in plan.notices]}",
        )

    def test_run_tick_hands_delivery_a_typed_plan(self) -> None:
        world, t_tick = _idle_world()
        with tempfile.TemporaryDirectory() as td:
            _report, plan = _capture_execute(
                lambda: run_tick(
                    state_dir=Path(td),
                    machine="mac-test",
                    runner=world,
                    notifier=FakeNotifier(),
                    ao_bin="ao",
                    now=lambda: t_tick,
                )
            )
        self._assert_typed(plan)

    def _main_plan(self, argv: list[str]) -> object:
        world, t_tick = _idle_world()
        real_build = TickEnv.build

        def pinned_build(*args, **kwargs):
            if kwargs.get("now") is None:
                kwargs["now"] = lambda: t_tick
            return real_build(*args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            with mock.patch.object(TickEnv, "build", side_effect=pinned_build):
                _result, plan = _capture_execute(
                    lambda: main(
                        [*argv, "--state-dir", str(state_dir), "--json"],
                        runner=world,
                        notifier=FakeNotifier(),
                        ao_bin="ao",
                        gh_bin="gh",
                        stdout=io.StringIO(),
                    )
                )
        return plan

    def test_the_dry_tick_hands_delivery_a_typed_plan(self) -> None:
        self._assert_typed(self._main_plan(["tick", "--dry-run"]))

    def test_the_preview_hands_delivery_a_typed_plan(self) -> None:
        self._assert_typed(self._main_plan(["detect"]))


if __name__ == "__main__":
    unittest.main()
