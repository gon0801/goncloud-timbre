"""What this tick may act on, why a fact waits, and the plan that says so.

`View.of` is the one place that reads `TickConfig.only_projects`. Every later
decision asks the View whether it may touch a project, so the two meanings that
used to be checked in a dozen places (`--only-project`, and a project left unread)
cannot drift apart: a project with a `PROJECT` gap is handled exactly like one
outside `--only-project`.

`retain` runs the tick's filters in the order they have always run and hands back
what survived plus a `Held` per fact it held. Each `Held.reason` names today's
event, so one loop emits them all.

`decide` is the whole tick's judgement with no effect of its own: it reads the
`Foto`, the `Ledger` and the `SilenceStore`, and answers a `Plan`. `delivery`
executes that plan in the order the tick has always used. Because nothing here
writes, `timbre detect --state-dir` shows the same keys, client message ids and
hold reasons a dry-run tick would send (plan §3.2, §5 #9).
"""

from __future__ import annotations

from collections.abc import Callable, Container, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from timbre import keys as timbre_keys
from timbre.detector import detect
from timbre.ledger import Baseline, F1Anchor, Ledger, resolve_anchors
from timbre.models import (
    KINDS,
    MAX_NOTICE_LEN,
    Deferral,
    Foto,
    GapScope,
    Hecho,
    HoldReason,
    ReadGap,
    SessionSnapshot,
    find_live_orchestrator,
    format_utc_timestamp,
    notice_head,
    parse_utc_timestamp,
)
from timbre.quota import QuotaStep, is_quota_error, step as quota_step

if TYPE_CHECKING:  # no runtime import: the tick owns the config and imports this module
    from timbre.tick import TickConfig
    from timbre.store import SilenceStore

ProviderLookup = Callable[[str, str], str | None]

# A project left unread this long, for any reason, sounds once per episode (plan §3.4).
UNREADABLE_ALERT_SECONDS = 600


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

    PR-F2b added `SILENCED` and `ESCALATED` to `F2_ci_done.keeps_edge_on`; no caller
    has a second copy of the rule.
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
        # The F2b row decides: since PR-F2b a silence keeps it too, like F9 and F7.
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


# -- what goes out ------------------------------------------------------------------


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
    def target(self) -> Any:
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


def _notice_text(notice: Notice) -> str:
    if len(notice.facts) == 1:
        body = " ".join(notice.facts[0].summary.split())
    else:
        body = "; ".join(
            f"{hecho.kind}: {' '.join(hecho.summary.split())}" for hecho in notice.facts
        )
    return f"{notice_head(notice.kind_label, notice.project_id)}{body}"


def format_notice_message(notice: Notice) -> str:
    """Format one coordinator nudge with the notice prefix, cut to the message cap."""
    raw = _notice_text(notice)
    if len(raw) <= MAX_NOTICE_LEN:
        return raw
    return raw[: MAX_NOTICE_LEN - 3] + "..."


def format_timbre_message(hecho: Hecho) -> str:
    """Format a single fact as a coordinator nudge."""
    return format_notice_message(Notice(facts=(hecho,)))


def _coalesce_hechos(hechos: Sequence[Hecho]) -> tuple[Notice, ...]:
    """Send one notice per quiet occasion: a worker's F1 and its PRs' F2_ci_done share it."""
    grouped: dict[tuple[str, str, str | None, str], list[Hecho]] = {}
    batches: list[list[Hecho]] = []
    for hecho in hechos:
        key = (
            (hecho.project_id, hecho.target, hecho.orchestrator_id, hecho.session_id)
            if KINDS[hecho.kind].groups_with
            and hecho.target == "orchestrator"
            and hecho.session_id is not None
            else None
        )
        if key is None:
            batches.append([hecho])
            continue
        batch = grouped.get(key)
        if batch is None:
            batch = grouped[key] = []
            batches.append(batch)
        batch.append(hecho)
    return tuple(
        Notice(facts=tuple(sorted(batch, key=lambda hecho: (hecho.kind, hecho.fact_key))))
        for batch in batches
    )


def _fit_notices(notices: Sequence[Notice]) -> tuple[Notice, ...]:
    """Split a notice the message cap would truncate, so no fact is lost to the cut."""
    fitted: list[Notice] = []
    for notice in notices:
        remaining = list(notice.facts)
        while remaining:
            chosen: list[Hecho] = []
            for hecho in remaining:
                if chosen and len(
                    _notice_text(Notice(facts=tuple([*chosen, hecho])))
                ) > MAX_NOTICE_LEN:
                    break
                chosen.append(hecho)
            fitted.append(Notice(facts=tuple(chosen)))
            remaining = remaining[len(chosen) :]
    return tuple(fitted)


def _split_by_recovery(
    notices: Sequence[Notice],
    recovery_cids: Mapping[str, str],
) -> tuple[tuple[Notice, str | None], ...]:
    """Split each notice by the client_message_id its facts were last sent under."""
    batches: list[tuple[Notice, str | None]] = []
    for notice in notices:
        groups: dict[str | None, list[Hecho]] = {}
        seen: list[str | None] = []
        for hecho in notice.facts:
            cid = recovery_cids.get(hecho.fact_key)
            batch = groups.get(cid)
            if batch is None:
                batch = groups[cid] = []
                seen.append(cid)
            batch.append(hecho)
        for cid in seen:
            batches.append((Notice(facts=tuple(groups[cid])), cid))
    return tuple(batches)


def plan_notices(
    hechos: Sequence[Hecho],
    recovery_cids: Mapping[str, str],
) -> tuple[tuple[Notice, str | None], ...]:
    """Plan one send per quiet occasion, per unconfirmed message, and per message cap."""
    planned: list[tuple[Notice, str | None]] = []
    for notice, cid in _split_by_recovery(_coalesce_hechos(hechos), recovery_cids):
        for fitted in _fit_notices((notice,)):
            planned.append((fitted, cid))
    return tuple(planned)


# -- the texts David reads ----------------------------------------------------------

# Re-exported for whoever imports it from here; the key lives in `timbre.keys`.
fact_client_message_id = timbre_keys.client_message_id

_FRIENDLY_MACHINES: dict[str, str] = {
    "mac.lan": "MacBook Pro",
    "gons-mac-mini-2.local": "Mac Mini",
    "gons-mac-mini.local": "Mac Mini",
    "gons-mac-mini-2": "Mac Mini",
    "gon-pc": "Gon-PC",
}

_GAP_REASONS: dict[str, str] = {
    "transient": "Agent Orchestrator tardó demasiado en responder",
    "missing": "una sesión desapareció mientras Timbre la leía",
    "rejected": "Agent Orchestrator rechazó la lectura por permisos",
    "contract": "Agent Orchestrator devolvió una respuesta que Timbre no entiende",
}


def _friendly_machine_name(machine: str) -> str:
    return _FRIENDLY_MACHINES.get(machine.strip().lower(), machine)


def _format_david_hecho_message(hecho: Hecho, machine: str) -> str:
    friendly = _friendly_machine_name(machine)
    pid = hecho.project_id
    if hecho.kind == "F4_orch_terminated":
        return (
            f"Timbre en {friendly}, proyecto {pid}.\n"
            f"Se cerró el coordinador y queda trabajo pendiente. "
            f"Abre Agent Orchestrator en {friendly} para reanudarlo."
        )
    if hecho.kind == "F5_stalled_2h":
        return (
            f"Timbre en {friendly}, proyecto {pid}.\n"
            f"El proyecto lleva más de 2 horas sin avance y tiene trabajo pendiente. "
            f"Revisa Agent Orchestrator en {friendly} para ver si está detenido."
        )
    return f"Timbre en {friendly}, proyecto {pid}.\n{hecho.summary}"


def _format_nonstandard_alert(session: SessionSnapshot, machine: str) -> str:
    friendly = _friendly_machine_name(machine)
    if session.activity == "waiting_input":
        return (
            f"Timbre en {friendly}.\n"
            f"La sesión {session.id} del proyecto {session.project_id} está esperando a una persona.\n"
            "Qué significa: no va a avanzar hasta que alguien le responda, y Timbre no la despierta. "
            f"Hace falta que revises Agent Orchestrator en {friendly} y le contestes. "
            "Este aviso llega una sola vez por sesión."
        )
    raw = session.activity_detail or "desconocida"
    return (
        f"Timbre en {friendly}.\n"
        f"La sesión {session.id} del proyecto {session.project_id} reporta una actividad "
        f"que Timbre no conoce ({raw}).\n"
        "Qué significa: ese proyecto puede quedarse quieto sin aviso mientras dure, y Timbre "
        "no despierta la sesión. No hace falta que hagas nada si pasa una sola vez; si se repite, "
        f"revisa la versión de Agent Orchestrator en {friendly}. "
        "Este aviso llega una sola vez por sesión."
    )


def _gap_drift_text(gap: ReadGap, machine: str, ao_version: str) -> str:
    friendly = _friendly_machine_name(machine)
    project = gap.project_ids[0] if gap.project_ids else None
    if gap.scope is GapScope.PROJECT:
        outcome = "Timbre dejó ese proyecto sin revisar y siguió con los demás proyectos."
    else:
        outcome = "Timbre ignoró esa sesión y siguió con los demás proyectos."
    return (
        f"Timbre en {friendly}.\n"
        f"Contrato roto con Agent Orchestrator {ao_version}: devolvió una respuesta "
        "que Timbre no entiende.\n"
        f"Proyecto: {project or 'sin determinar'}. "
        f"Sesión: {gap.session_id or 'sin determinar'}.\n"
        f"{outcome} No hace falta que hagas nada si pasa una sola vez; si se repite, "
        f"revisa la versión de Agent Orchestrator en {friendly}."
    )


def _unreadable_text(project_id: str, gap: ReadGap, since: datetime, machine: str) -> str:
    friendly = _friendly_machine_name(machine)
    session = f" Sesión: {gap.session_id}." if gap.session_id else ""
    reason = _GAP_REASONS.get(gap.fault, "Timbre no pudo leerlo")
    return (
        f"Timbre en {friendly}, proyecto {project_id}.\n"
        f"Timbre no puede revisar este proyecto desde las {since.strftime('%H:%M')} UTC; "
        "los demás proyectos siguen revisándose.\n"
        f"Motivo: {reason}.{session}\n"
        f"Si sigue así, revisa Agent Orchestrator en {friendly}."
    )


def _remigrated_text(machine: str) -> str:
    friendly = _friendly_machine_name(machine)
    return (
        f"Timbre en {friendly}.\n"
        "El estado interno volvió a la versión 1 después de haberse migrado, así que "
        "Timbre lo migrará otra vez.\n"
        "Qué significa: algún clon o proceso viejo escribió en esa carpeta; no se "
        "repetirán los avisos que ya se entregaron.\n"
        "Si no lo hiciste tú, revisa qué versión de Timbre corre en esa máquina."
    )


# -- the plan -----------------------------------------------------------------------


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
class PlannedNotice:
    """One notice ready to send, with everything the send needs already decided."""

    notice: Notice
    recovery_cid: str | None
    keys: tuple[str, ...]
    spoken_for: tuple[str, ...]
    anchors: Mapping[str, F1Anchor]


@dataclass(frozen=True, slots=True)
class Remigrated:
    """A v1 state found again after a migration: one Telegram per file fingerprint."""

    fact_key: str
    text: str
    machine: str
    fingerprint: str


def remigrated_alert(ledger: Ledger, machine: str) -> Remigrated | None:
    """The alert an old process earns writing a v1 state after a migration.

    It is decided before AO is read, because the first write of the tick turns that
    state into v2 and the evidence is gone: a broken contract on the same tick must
    not swallow it.
    """
    if not ledger.remigrated_v1:
        return None
    fingerprint = ledger.remigrated_fingerprint or ""
    return Remigrated(
        fact_key=timbre_keys.remigrated_v1(machine, fingerprint),
        text=_remigrated_text(machine),
        machine=machine,
        fingerprint=fingerprint,
    )


@dataclass(frozen=True, slots=True)
class Plan:
    """Everything this tick decided, in the order the tick delivers it."""

    view: View
    quota: QuotaStep
    quota_scope: frozenset[str]
    wake: tuple[WakeEvent, ...]
    nonstandard: tuple[NonstandardNote, ...]
    drift: tuple[DriftGap, ...]
    unreadable: tuple[UnreadableNote, ...]
    unreadable_clears: tuple[str, ...]
    unreadable_started: tuple[str, ...]
    notices: tuple[PlannedNotice | DavidAlert, ...]
    held: tuple[Held, ...]
    held_ci: frozenset[tuple[str, int]]
    ci_holds: tuple[tuple[tuple[str, int], HoldReason], ...]
    baseline: Baseline
    anchors: dict[str, F1Anchor]
    hechos_count: int
    cut_events: tuple[dict[str, Any], ...] = ()
    reports_error: str | None = None


def _quota_project_scope(foto: Foto, state: Ledger, view: View) -> frozenset[str]:
    """The projects the quota machine may touch this tick.

    The filter is whatever `--only-project` (narrowed by the projects read whole)
    already says, applied only to the projects the machine can reach, so every wait
    outside it keeps its state exactly as it was.
    """
    candidates = (
        {project.id for project in foto.projects}
        | {session.project_id for session in foto.sessions}
        | set(state.quota.projects())
    )
    return frozenset(pid for pid in candidates if view.allows(pid))


def _spoken_for_keys(
    notice: Notice,
    sessions_by_id: Mapping[str, SessionSnapshot],
) -> tuple[str, ...]:
    """The F1 keys a cut in this notice speaks for, at send time."""
    spoken: list[str] = []
    for hecho in notice.facts:
        if hecho.kind != "F7_turn_cut" or not hecho.session_id:
            continue
        session = sessions_by_id.get(hecho.session_id)
        if session is not None:
            spoken.append(
                timbre_keys.f1(
                    hecho.project_id,
                    hecho.session_id,
                    _stamp(session.last_activity_at),
                )
            )
    return tuple(spoken)


def _anchors_for(
    notice: Notice,
    sessions_by_id: Mapping[str, SessionSnapshot],
    orch: SessionSnapshot,
    at: datetime,
) -> dict[str, F1Anchor]:
    """The F1 anchor of each F9 in this notice: the idle spell it found and the coordinator."""
    anchors: dict[str, F1Anchor] = {}
    for hecho in notice.facts:
        if hecho.kind != "F9_worker_new" or not hecho.session_id:
            continue
        worker = sessions_by_id.get(hecho.session_id)
        if worker is not None and worker.activity == "idle":
            anchors[hecho.fact_key] = F1Anchor(
                project_id=hecho.project_id,
                idle_at=_stamp(worker.last_activity_at),
                orch_last_at=_stamp(orch.last_activity_at),
                orch_id=orch.id,
                sent_at=at,
            )
    return anchors


def _stamp(value: datetime) -> str:
    return format_utc_timestamp(value)


def plan_gaps(foto: Foto, state: Ledger) -> tuple[DriftGap, ...]:
    """One `read_gap` note per gap; a broken contract also earns one Telegram per template."""
    announced: set[str] = set()
    planned: list[DriftGap] = []
    for gap in foto.gaps:
        fields: dict[str, Any] = {
            "scope": gap.scope.value,
            "project_ids": list(gap.project_ids),
            "session_id": gap.session_id,
            "command": gap.command,
            "fault": gap.fault,
            "detail": gap.detail,
        }
        alert: DavidAlert | None = None
        if gap.fault == "contract":
            drift_key = timbre_keys.drift(foto.machine, foto.ao_version, gap.command)
            if not (
                drift_key in announced
                or state.marks.delivered(drift_key)
                or state.alerts.queued(drift_key)
            ):
                alert = DavidAlert(
                    fact_key=drift_key,
                    text=_gap_drift_text(gap, foto.machine, foto.ao_version),
                    kind="cli_contract_error",
                )
            announced.add(drift_key)
            fields["drift_key"] = drift_key
        planned.append(DriftGap(fields=fields, alert=alert))
    return tuple(planned)


def plan_nonstandard(foto: Foto, state: Ledger, silence: "SilenceStore", view: View) -> tuple[NonstandardNote, ...]:
    """One note per session in an activity Timbre neither wakes nor understands."""
    planned: list[NonstandardNote] = []
    for session in foto.sessions:
        if session.is_terminated or session.activity not in ("waiting_input", "unknown"):
            continue
        if not view.allows(session.project_id):
            continue
        key = timbre_keys.nonstandard(foto.machine, session)
        if silence.is_silenced(session.project_id):
            planned.append(
                NonstandardNote(
                    project_id=session.project_id,
                    session_id=session.id,
                    activity=session.activity,
                    activity_detail=session.activity_detail,
                    suppressed=True,
                )
            )
            continue
        if state.nonstandard_notified(key):
            continue
        planned.append(
            NonstandardNote(
                project_id=session.project_id,
                session_id=session.id,
                activity=session.activity,
                activity_detail=session.activity_detail,
                alert=DavidAlert(
                    fact_key=key,
                    text=_format_nonstandard_alert(session, foto.machine),
                    kind=f"{session.activity}_activity",
                    project_id=session.project_id,
                    sticky=True,
                ),
            )
        )
    return tuple(planned)


def plan_unreadable(
    foto: Foto, state: Ledger, silence: "SilenceStore", view: View
) -> tuple[tuple[UnreadableNote, ...], ...]:
    """Keep `unreadable_since` per project and sound once per episode after ten minutes.

    Answers the alerts, the episodes that start now, and the projects this tick reads
    whole again: the delivery applies the last two in the tick's order.
    """
    unread = foto.unread_projects()
    cleared = tuple(
        pid for pid in state.unreadable_projects() if pid not in unread and view.scoped(pid)
    )
    first_gap: dict[str, ReadGap] = {}
    for gap in foto.gaps:
        if gap.scope is GapScope.PROJECT:
            for pid in gap.project_ids:
                first_gap.setdefault(pid, gap)

    started: list[str] = []
    notes: list[UnreadableNote] = []
    for pid in sorted(unread):
        if not view.scoped(pid):
            continue
        since_raw = state.unreadable_at(pid)
        try:
            since = parse_utc_timestamp(since_raw) if since_raw else None
        except ValueError:
            since = None
        if since is None:
            since = foto.captured_at
            started.append(pid)
        if (foto.captured_at - since).total_seconds() < UNREADABLE_ALERT_SECONDS:
            continue
        key = timbre_keys.unreadable(foto.machine, pid, since)
        if state.marks.delivered(key) or state.alerts.queued(key):
            continue
        gap = first_gap.get(pid)
        notes.append(
            UnreadableNote(
                project_id=pid,
                alert=DavidAlert(
                    fact_key=key,
                    text=_unreadable_text(pid, gap, since, foto.machine) if gap is not None else "",
                    kind="project_unreadable",
                    project_id=pid,
                ),
                suppressed=silence.is_silenced(pid),
            )
        )
    return tuple(notes), tuple(started), cleared


def _wake_events(
    foto: Foto,
    state: Ledger,
    view: View,
    resets: frozenset[str],
    blocked: frozenset[str],
) -> tuple[WakeEvent, ...]:
    """The wake checks this tick can answer, against the attention a quota entry reset."""
    checks = tuple((pid, rec) for pid, rec in state.attention.checks() if pid not in resets)
    planned: list[WakeEvent] = []
    for pid, rec in checks:
        if not view.allows(pid):
            continue
        if pid in blocked:
            # A quota probe is answered by a healthy turn, which also closes the
            # incident. Keep the check: discarding it here would lose the wake.
            continue
        orch = find_live_orchestrator(foto.sessions, pid, preferred_id=rec.orch_id)
        if orch is None or rec.sent_at is None:
            continue
        sent_at = rec.sent_at
        turn = orch.last_turn
        if turn is None or turn.started_at < sent_at:
            continue
        if turn.state == "completed":
            finished_at = turn.completed_at or orch.last_activity_at
            planned.append(
                WakeEvent(
                    outcome="confirmed",
                    project_id=pid,
                    orch_id=orch.id,
                    fact_key=rec.fact_key or "",
                    turn_id=turn.id,
                    wake_latency_s=int((finished_at - sent_at).total_seconds()),
                )
            )
        elif turn.state == "failed":
            planned.append(
                WakeEvent(
                    outcome="failed",
                    project_id=pid,
                    orch_id=orch.id,
                    fact_key=rec.fact_key or "",
                    turn_id=turn.id,
                    quota_failed=is_quota_error(turn.error),
                    detail=(turn.error or "")[:200],
                )
            )
    return tuple(planned)


def decide(
    foto: Foto,
    ledger: Ledger,
    silence: "SilenceStore",
    config: "TickConfig",
    *,
    default_provider: ProviderLookup,
) -> Plan:
    """Decide the whole tick without touching the ledger, the silence store or the world."""
    view = View.of(foto, config)
    scope = _quota_project_scope(foto, ledger, view)
    quota = quota_step(
        ledger.quota,
        foto,
        projects=scope,
        now=foto.captured_at,
        machine=_friendly_machine_name(foto.machine),
        default_provider=default_provider,
    )
    resets = frozenset(
        event.fields["project_id"]
        for event in quota.events
        if event.name == "quota_wait_enter"
    )
    blocked = quota.blocked

    drift = plan_gaps(foto, ledger)
    unreadable, started, cleared = plan_unreadable(foto, ledger, silence, view)
    nonstandard = plan_nonstandard(foto, ledger, silence, view)
    wake = _wake_events(foto, ledger, view, resets, blocked)

    f1_baselines, surviving_anchors = resolve_anchors(ledger.f1_anchors, foto, ledger.marks)
    detection = detect(
        foto,
        baseline=ledger.baseline,
        projects=view.processed,
        f1_anchors=f1_baselines,
        config=config.detector,
    )
    baseline, cut_events = ledger.baseline.remember_cuts(detection.hechos)

    nonstandard_pids = {
        session.project_id
        for session in foto.sessions
        if session.role == "orchestrator"
        and not session.is_terminated
        and session.activity in ("waiting_input", "unknown")
        and view.allows(session.project_id)
    }
    retention = retain(
        detection.hechos,
        blocked=blocked,
        nonstandard=frozenset(nonstandard_pids),
        silenced=silence.is_silenced,
        delivered=ledger.marks.delivered,
        held_ci=detection.held_ci,
        quota_back=quota.probes,
    )

    ci_holds: list[tuple[tuple[str, int], HoldReason]] = []
    for item in retention.held:
        edge = ci_edge(item.hecho)
        if edge is not None and ci_kept_by(item.reason, [edge]):
            ci_holds.append((edge, item.reason))

    sessions_by_id = {session.id: session for session in foto.sessions}
    recovery_cids: dict[str, str] = {}
    for hecho in retention.kept:
        prior = ledger.marks.get(hecho.fact_key)
        if prior is not None and prior.status == "pending_send":
            recovery_cids[hecho.fact_key] = (
                prior.client_message_id or fact_client_message_id(hecho.fact_key)
            )

    notices: list[PlannedNotice | DavidAlert] = []
    for notice, recovery_cid in plan_notices(retention.kept, recovery_cids):
        if notice.target == "david":
            notices.append(
                DavidAlert(
                    fact_key=notice.fact_key,
                    text=_format_david_hecho_message(notice.lead, foto.machine),
                    kind=notice.kind_label,
                    project_id=notice.project_id,
                )
            )
            continue
        keys: tuple[str, ...] = tuple(hecho.fact_key for hecho in notice.facts)
        keys += tuple(
            key
            for hecho in notice.facts
            if KINDS[hecho.kind].covers_reports
            for key in retention.covered_f8.get(hecho.session_id or "", ())
        )
        orch = sessions_by_id.get(notice.orchestrator_id or "")
        notices.append(
            PlannedNotice(
                notice=notice,
                recovery_cid=recovery_cid,
                keys=keys,
                spoken_for=_spoken_for_keys(notice, sessions_by_id),
                anchors=(
                    _anchors_for(notice, sessions_by_id, orch, foto.captured_at)
                    if orch is not None
                    else {}
                ),
            )
        )

    return Plan(
        view=view,
        quota=quota,
        quota_scope=scope,
        wake=wake,
        nonstandard=nonstandard,
        drift=drift,
        unreadable=unreadable,
        unreadable_clears=cleared,
        unreadable_started=started,
        notices=tuple(notices),
        held=retention.held,
        held_ci=detection.held_ci,
        ci_holds=tuple(ci_holds),
        baseline=baseline,
        anchors=dict(surviving_anchors),
        hechos_count=len(retention.counted),
        cut_events=tuple(cut_events),
        reports_error=foto.reports_error,
    )


def kept_ci(
    plan: Plan,
    deferrals: Sequence[tuple[tuple[str, int], Deferral]],
) -> frozenset[tuple[str, int]]:
    """The CI edges this tick keeps: the detector's holds, the gate holds and the deferrals."""
    kept = set(plan.held_ci)
    for edge, reason in plan.ci_holds:
        kept.update(ci_kept_by(reason, [edge]))
    for edge, reason in deferrals:
        kept.update(ci_kept_by(reason, [edge]))
    return frozenset(kept)
