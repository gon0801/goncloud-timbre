"""What this tick may act on, and why a fact waits.

`View.of` is the one place that reads `TickConfig.only_projects`. Every later
decision asks the View whether it may touch a project, so the two meanings that
used to be checked in a dozen places (`--only-project`, and a project left unread)
cannot drift apart: a project with a `PROJECT` gap is handled exactly like one
outside `--only-project`.

`retain` runs the tick's filters in the order they have always run and hands back
what survived plus a `Held` per fact it held. Each `Held.reason` names today's
event, so one loop emits them all.
"""

from __future__ import annotations

from collections.abc import Callable, Container, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from timbre.models import KINDS, Deferral, Foto, GapScope, Hecho, HoldReason

if TYPE_CHECKING:  # no runtime import: dispatch owns the tick and imports this module
    from timbre.dispatch import TickConfig


@dataclass(frozen=True, slots=True)
class View:
    """The part of the Foto this tick may act on.

    - `processed`: every project inside `--only-project` (when given) that was read
      whole. `detect` and `Baseline.advance` take exactly this set.
    - `pr_frozen`: the projects whose PRs are unknown this tick (a `gh` gap or a
      `PRS` gap), so nobody concludes a PR closed.
    - `only` and `unread` are kept so `allows` can answer for a project that is not
      in the Foto at all, such as one with a quota wait left from an earlier tick.
    """

    foto: Foto | None
    processed: frozenset[str]
    pr_frozen: frozenset[str]
    only: Container[str] | None = None
    unread: frozenset[str] = frozenset()

    @classmethod
    def of(cls, foto: Foto | None, config: "TickConfig") -> View:
        """Build the View; `foto=None` is the pre-read View that only knows the filter."""
        only = config.only_projects
        if foto is None:
            return cls(foto=None, processed=frozenset(), pr_frozen=frozenset(), only=only)
        unread = foto.unread_projects()
        every = {project.id for project in foto.projects} | {
            session.project_id for session in foto.sessions
        }
        processed = frozenset(
            pid for pid in every if pid not in unread and (only is None or pid in only)
        )
        failed_repos = {repo.lower() for repo in foto.failed_gh_repos}
        pr_frozen = frozenset(
            pid for gap in foto.gaps if gap.scope is GapScope.PRS for pid in gap.project_ids
        ) | frozenset(
            project.id
            for project in foto.projects
            if project.github_repo and project.github_repo.lower() in failed_repos
        )
        return cls(
            foto=foto,
            processed=processed,
            pr_frozen=pr_frozen,
            only=only,
            unread=unread,
        )

    def allows(self, project_id: str) -> bool:
        """Whether this tick may act on the project, the way `--only-project` did."""
        return project_id not in self.unread and (
            self.only is None or project_id in self.only
        )

    def scoped(self, project_id: str) -> bool:
        """Whether the project is inside `--only-project`, before any read is known."""
        return self.only is None or project_id in self.only


@dataclass(frozen=True, slots=True)
class Held:
    """A fact this tick did not act on, and the filter that held it."""

    hecho: Hecho
    reason: HoldReason


@dataclass(frozen=True, slots=True)
class Retention:
    """What the filters let through, what they held, and the evidence they keep.

    `counted` is the list as it stood after the nonstandard hold and before the
    silenced and F8 holds: it is the tick's `hechos_count`, which has never counted
    those two.
    """

    kept: tuple[Hecho, ...]
    counted: tuple[Hecho, ...]
    held: tuple[Held, ...]
    ci_kept: frozenset[tuple[str, int]]
    covered_f8: dict[str, tuple[str, ...]]


def ci_edge(hecho: Hecho) -> tuple[str, int] | None:
    """The PR whose CI edge this fact reports, if it reports one."""
    if KINDS[hecho.kind].edge != "baseline_ci" or hecho.pr_number is None:
        return None
    return (hecho.project_id, hecho.pr_number)


def ci_kept_by(
    reason: HoldReason | Deferral,
    prs: Iterable[tuple[str, int]],
) -> frozenset[tuple[str, int]]:
    """The CI edges a hold or deferral keeps alive, decided by the `KINDS` row.

    PR-F2b only has to add the reason to `F2_ci_done.keeps_edge_on`; no caller has a
    second copy of the rule.
    """
    if reason in KINDS["F2_ci_done"].keeps_edge_on:
        return frozenset(prs)
    return frozenset()


def retain(
    hechos: Sequence[Hecho],
    *,
    blocked: frozenset[str] = frozenset(),
    nonstandard: frozenset[str] = frozenset(),
    silenced: Callable[[str], bool],
    delivered: Callable[[str], bool],
    held_ci: frozenset[tuple[str, int]] = frozenset(),
    quota_back: Sequence[Hecho] = (),
) -> Retention:
    """Apply the tick's filters, in the order they have always run.

    quota -> the Q probes it did not hold -> a coordinator that is not idle ->
    silenced or already delivered -> a report the notice already covers.
    """
    held: list[Held] = []
    kept: list[Hecho] = []

    # A project waiting for a provider holds every fact but the one announcing a
    # terminated coordinator: that one is David's to act on, not the coordinator's.
    for hecho in hechos:
        if blocked and hecho.project_id in blocked and hecho.kind != "F4_orch_terminated":
            held.append(Held(hecho, HoldReason.QUOTA))
        else:
            kept.append(hecho)
    kept.extend(quota_back)

    # A coordinator that is not idle cannot be woken, so its orchestrator facts wait.
    if nonstandard:
        still_live: list[Hecho] = []
        for hecho in kept:
            if hecho.project_id in nonstandard and hecho.target == "orchestrator":
                held.append(Held(hecho, HoldReason.NONSTANDARD))
            else:
                still_live.append(hecho)
        kept = still_live

    counted = tuple(kept)

    # A silenced project, and a fact already delivered, never sound again.
    live: list[Hecho] = []
    for hecho in kept:
        if silenced(hecho.project_id):
            held.append(Held(hecho, HoldReason.SILENCED))
        elif not delivered(hecho.fact_key):
            live.append(hecho)
    kept = live

    # A notice already going out tells the coordinator to read the same transcript:
    # it covers the report only while unsent, and carries the report's key.
    covered_sessions = {
        hecho.session_id
        for hecho in kept
        if KINDS[hecho.kind].covers_reports and hecho.session_id is not None
    }
    covered_f8: dict[str, list[str]] = {}
    if covered_sessions:
        still_live = []
        for hecho in kept:
            if hecho.kind == "F8_worker_report" and hecho.session_id in covered_sessions:
                covered_f8.setdefault(hecho.session_id, []).append(hecho.fact_key)
                held.append(Held(hecho, HoldReason.F8_COVERED))
            else:
                still_live.append(hecho)
        kept = still_live

    ci_kept: set[tuple[str, int]] = set(held_ci)
    for item in held:
        # The quota hold freezes the project's PR baseline through `pr_frozen`, so it
        # needs no separate keep; only the two holds the old code kept edges for do.
        if item.reason not in (HoldReason.NONSTANDARD, HoldReason.SILENCED):
            continue
        edge = ci_edge(item.hecho)
        if edge is not None:
            ci_kept.update(ci_kept_by(item.reason, [edge]))
    return Retention(
        kept=tuple(kept),
        counted=counted,
        held=tuple(held),
        ci_kept=frozenset(ci_kept),
        covered_f8={sid: tuple(keys) for sid, keys in covered_f8.items()},
    )
