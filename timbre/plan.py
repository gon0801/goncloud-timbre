"""The typed plan: what one tick decided, before anything touches the world.

`decide` builds these values and `delivery` executes them. A coordinator notice is
one of five closed dataclasses, so the delivery dispatches it without an
`isinstance` on a union and without asking whether this tick is a rehearsal: the
outlet it was given is the only difference between acting and announcing.

These types are re-exported from `timbre.decide`, where the rest of the judgement
lives, so every existing import keeps working. `View` lives here because the queue
carries it (`RetryContext`) and because `Plan`, which stays in `decide`, names the
`View` this tick read.
"""

from __future__ import annotations

from collections.abc import Container, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from timbre.baseline import F1Anchor
from timbre.models import (
    KINDS,
    ActivityState,
    FactTarget,
    Foto,
    Hecho,
    HoldReason,
)

if TYPE_CHECKING:  # no runtime import: the tick owns the config and imports this module
    from timbre.tick import TickConfig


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
        pr_frozen = foto.pr_unreadable_projects()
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
    """What the filters let through and what they held.

    `counted` is the list as it stood after the nonstandard hold and before the
    silenced and F8 holds: it is the tick's `hechos_count`, which has never counted
    those two.
    """

    kept: tuple[Hecho, ...]
    counted: tuple[Hecho, ...]
    held: tuple[Held, ...]
    covered_f8: dict[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class Notice:
    """One coordinator send: a single fact, or every fact of one quiet occasion."""

    facts: tuple[Hecho, ...]

    @property
    def lead(self) -> Hecho:
        return self.facts[0]

    @property
    def project_id(self) -> str:
        return self.lead.project_id

    @property
    def target(self) -> FactTarget:
        return self.lead.target

    @property
    def orchestrator_id(self) -> str | None:
        return self.lead.orchestrator_id

    @property
    def kind_label(self) -> str:
        return "+".join(sorted({hecho.kind for hecho in self.facts}))

    @property
    def fact_key(self) -> str:
        return "|".join(hecho.fact_key for hecho in self.facts)

    @property
    def counts_toward_streak(self) -> bool:
        """A delivered notice counts as unanswered unless all it carries is exempt."""
        return any(KINDS[hecho.kind].counts_toward_streak for hecho in self.facts)


@dataclass(frozen=True, slots=True)
class DavidAlert:
    """One Telegram to David, with the key that makes it sound once per episode."""

    fact_key: str
    text: str
    kind: str
    project_id: str | None = None
    sticky: bool = False


@dataclass(frozen=True, slots=True)
class DriftGap:
    """One read gap: its `read_gap` event, and the once-per-template Telegram it earns."""

    fields: Mapping[str, Any]
    alert: DavidAlert | None = None


@dataclass(frozen=True, slots=True)
class UnreadableNote:
    """One project left unread: whether the episode starts here, and what it says."""

    project_id: str
    alert: DavidAlert | None = None
    suppressed: bool = False


@dataclass(frozen=True, slots=True)
class NonstandardNote:
    """One session in an activity Timbre does not wake."""

    project_id: str
    session_id: str
    activity: str
    activity_detail: str | None
    alert: DavidAlert | None = None
    suppressed: bool = False


@dataclass(frozen=True, slots=True)
class NonstandardPlan:
    """The notes to sound and the projects whose coordinators wait this tick."""

    notes: tuple[NonstandardNote, ...]
    held_projects: frozenset[str]


@dataclass(frozen=True, slots=True)
class UnreadablePlan:
    """A project left unread: the notes to sound, the episodes starting and cleared."""

    notes: tuple[UnreadableNote, ...]
    started: tuple[str, ...]
    cleared: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WakeEvent:
    """A wake notice the coordinator answered, or failed to answer, this tick."""

    outcome: Literal["confirmed", "failed"]
    project_id: str
    orch_id: str
    fact_key: str
    turn_id: str
    wake_latency_s: int | None = None
    quota_failed: bool = False
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class Remigrated:
    """A v1 state found again after a migration: one Telegram per file fingerprint."""

    fact_key: str
    text: str
    machine: str
    fingerprint: str


@dataclass(frozen=True, slots=True)
class QuotaNotice:
    """One provider wait entry notice, and the silence that suppresses it.

    The suppression is decided here, like every other hold, so a rehearsal and a real
    tick answer the same; the outlet only sends it or announces it.
    """

    project_id: str
    fact_key: str
    text: str
    suppressed: bool = False


# -- the five notice actions ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NotifyDavidAction:
    """A fact whose owner is David: one Telegram, announced with `dry_run_notify_david`."""

    alert: DavidAlert

    @property
    def project_id(self) -> str | None:
        return self.alert.project_id

    @property
    def kind_label(self) -> str:
        return self.alert.kind

    @property
    def fact_key(self) -> str:
        return self.alert.fact_key


@dataclass(frozen=True, slots=True)
class DeferNoticeAction:
    """A coordinator notice that waits because its session is not idle."""

    notice: Notice
    orch_id: str
    event_name: Literal["deferred_active", "deferred_not_idle"]
    activity: ActivityState

    @property
    def project_id(self) -> str:
        return self.notice.project_id

    @property
    def kind_label(self) -> str:
        return self.notice.kind_label

    @property
    def fact_key(self) -> str:
        return self.notice.fact_key


@dataclass(frozen=True, slots=True)
class SendNoticeAction:
    """A coordinator notice ready to send, with its cid and message already decided."""

    notice: Notice
    orch_id: str
    cid: str
    message: str
    keys: tuple[str, ...]
    spoken_for: tuple[str, ...]
    anchors: Mapping[str, F1Anchor]

    @property
    def project_id(self) -> str:
        return self.notice.project_id

    @property
    def kind_label(self) -> str:
        return self.notice.kind_label

    @property
    def fact_key(self) -> str:
        return self.notice.fact_key


@dataclass(frozen=True, slots=True)
class EscalateNoticeAction:
    """A coordinator that stopped answering: David hears it and the project is silenced."""

    notice: Notice
    orch_id: str
    reason: str
    alert: DavidAlert
    send_if_streak_moved: SendNoticeAction

    @property
    def project_id(self) -> str:
        return self.notice.project_id

    @property
    def kind_label(self) -> str:
        return self.notice.kind_label

    @property
    def fact_key(self) -> str:
        return self.notice.fact_key


@dataclass(frozen=True, slots=True)
class RecoverNoticeAction:
    """A pending send to verify with `--recover-only`, with the action it falls back to."""

    notice: Notice
    orch_id: str
    cid: str
    keys: tuple[str, ...]
    fallback: SendNoticeAction | EscalateNoticeAction

    @property
    def project_id(self) -> str:
        return self.notice.project_id

    @property
    def kind_label(self) -> str:
        return self.notice.kind_label

    @property
    def fact_key(self) -> str:
        return self.notice.fact_key


NoticeAction = (
    NotifyDavidAction
    | DeferNoticeAction
    | SendNoticeAction
    | EscalateNoticeAction
    | RecoverNoticeAction
)


__all__ = [
    "DavidAlert",
    "DeferNoticeAction",
    "DriftGap",
    "EscalateNoticeAction",
    "Held",
    "NonstandardNote",
    "NonstandardPlan",
    "Notice",
    "NoticeAction",
    "NotifyDavidAction",
    "QuotaNotice",
    "RecoverNoticeAction",
    "Remigrated",
    "Retention",
    "SendNoticeAction",
    "UnreadableNote",
    "UnreadablePlan",
    "View",
    "WakeEvent",
]
