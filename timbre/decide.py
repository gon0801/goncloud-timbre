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

from collections.abc import Callable, Container, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from timbre import keys as timbre_keys
from timbre.detector import detect
from timbre.ledger import Baseline, F1Anchor, Ledger, resolve_anchors
from timbre.models import (
    KINDS,
    MAX_NOTICE_LEN,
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
from timbre.plan import (
    DavidAlert,
    DeferNoticeAction,
    DriftGap,
    EscalateNoticeAction,
    Held,
    NonstandardNote,
    NonstandardPlan,
    Notice,
    NoticeAction,
    NotifyDavidAction,
    QuotaNotice,
    RecoverNoticeAction,
    Remigrated,
    Retention,
    SendNoticeAction,
    UnreadableNote,
    UnreadablePlan,
    WakeEvent,
)
from timbre.quota import QuotaStep, is_quota_error, step as quota_step
from timbre.texts import (
    david_hecho_message,
    escalation_text,
    friendly_machine_name,
    gap_contract_text,
    nonstandard_alert,
    remigrated_text,
    unreadable_text,
)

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


def ci_edge(hecho: Hecho) -> tuple[str, int] | None:
    """The PR whose CI edge this fact reports, if it reports one."""
    if KINDS[hecho.kind].edge != "baseline_ci" or hecho.pr_number is None:
        return None
    return (hecho.project_id, hecho.pr_number)


def retain(
    hechos: Sequence[Hecho],
    *,
    blocked: frozenset[str] = frozenset(),
    nonstandard: frozenset[str] = frozenset(),
    silenced: Callable[[str], bool],
    delivered: Callable[[str], bool],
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

    # Every fact that survives is delivered or held; a CI edge is kept until its fact
    # is delivered, and `Plan.kept_ci` reads the marks to decide that (Frontera 3).
    return Retention(
        kept=tuple(kept),
        counted=counted,
        held=tuple(held),
        covered_f8={sid: tuple(keys) for sid, keys in covered_f8.items()},
    )


# -- what goes out ------------------------------------------------------------------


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


# Re-exported for whoever imports it from here; the key lives in `timbre.keys`.
fact_client_message_id = timbre_keys.client_message_id


# -- the plan -----------------------------------------------------------------------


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
        text=remigrated_text(machine),
        machine=machine,
        fingerprint=fingerprint,
    )


@dataclass(frozen=True, slots=True)
class Plan:
    """Everything this tick decided, in the order the tick delivers it.

    `held_ci` is what the detector kept back (an edge whose worker may still push) and
    `ci_facts` carries every CI fact of this tick with its edge. A fact's edge is kept
    while a filter held it, whatever its mark says, and while its mark says this tick
    did not deliver it. A hold is not delivery: a rerun of the same head derives a key
    that was already delivered, and letting that mark release the edge would move the
    baseline past `pending` for the head that comes next.
    """

    view: View
    quota: QuotaStep
    quota_notices: tuple[QuotaNotice, ...]
    quota_scope: frozenset[str]
    wake: tuple[WakeEvent, ...]
    nonstandard: NonstandardPlan
    drift: tuple[DriftGap, ...]
    unreadable: UnreadablePlan
    notices: tuple[NoticeAction, ...]
    held: tuple[Held, ...]
    held_ci: frozenset[tuple[str, int]]
    ci_facts: tuple[tuple[tuple[str, int], str], ...]
    baseline: Baseline
    anchors: dict[str, F1Anchor]
    hechos_count: int
    cut_events: tuple[dict[str, Any], ...] = ()
    reports_error: str | None = None

    def _held_keys(self) -> frozenset[str]:
        """The fact keys the filters kept out of the notices this tick."""
        return frozenset(item.hecho.fact_key for item in self.held)

    def kept_ci(self, delivered: Callable[[str], bool]) -> frozenset[tuple[str, int]]:
        """The edges `Baseline.advance` keeps: the detector's holds, held facts, undelivered ones."""
        held_keys = self._held_keys()
        return self.held_ci | frozenset(
            edge
            for edge, fact_key in self.ci_facts
            if fact_key in held_keys or not delivered(fact_key)
        )

    def held_ci_events(self) -> frozenset[tuple[str, int]]:
        """The edges this tick reports as held, before any notice went out."""
        held_keys = self._held_keys()
        return self.held_ci | frozenset(
            edge for edge, fact_key in self.ci_facts if fact_key in held_keys
        )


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
    """The F1 keys this notice answers, for every kind whose row covers idle."""
    spoken: list[str] = []
    for hecho in notice.facts:
        if not KINDS[hecho.kind].covers_idle or not hecho.session_id:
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
                    text=gap_contract_text(gap, foto.machine, foto.ao_version),
                    kind="cli_contract_error",
                )
            announced.add(drift_key)
            fields["drift_key"] = drift_key
        planned.append(DriftGap(fields=fields, alert=alert))
    return tuple(planned)


def plan_nonstandard(
    foto: Foto, state: Ledger, silence: "SilenceStore", view: View
) -> NonstandardPlan:
    """One note per session Timbre neither wakes nor understands, and the projects it holds."""
    planned: list[NonstandardNote] = []
    held: set[str] = set()
    for session in foto.sessions:
        if not session.is_nonstandard or not view.allows(session.project_id):
            continue
        if session.role == "orchestrator":
            held.add(session.project_id)
        key = timbre_keys.nonstandard(foto.machine, session)
        suppressed = silence.is_silenced(session.project_id)
        if not suppressed and state.nonstandard_notified(key):
            continue
        planned.append(
            NonstandardNote(
                project_id=session.project_id,
                session_id=session.id,
                activity=session.activity,
                activity_detail=session.activity_detail,
                alert=(
                    None
                    if suppressed
                    else DavidAlert(
                        fact_key=key,
                        text=nonstandard_alert(session, foto.machine),
                        kind=f"{session.activity}_activity",
                        project_id=session.project_id,
                        sticky=True,
                    )
                ),
                suppressed=suppressed,
            )
        )
    return NonstandardPlan(notes=tuple(planned), held_projects=frozenset(held))


def plan_unreadable(
    foto: Foto, state: Ledger, silence: "SilenceStore", view: View
) -> UnreadablePlan:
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
                    text=unreadable_text(pid, gap, since, foto.machine) if gap is not None else "",
                    kind="project_unreadable",
                    project_id=pid,
                ),
                suppressed=silence.is_silenced(pid),
            )
        )
    return UnreadablePlan(notes=tuple(notes), started=tuple(started), cleared=cleared)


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
        if turn.state not in ("completed", "failed"):
            continue
        confirmed = turn.state == "completed"
        finished_at = turn.completed_at or orch.last_activity_at
        planned.append(
            WakeEvent(
                outcome="confirmed" if confirmed else "failed",
                project_id=pid,
                orch_id=orch.id,
                fact_key=rec.fact_key or "",
                turn_id=turn.id,
                wake_latency_s=(
                    int((finished_at - sent_at).total_seconds()) if confirmed else None
                ),
                quota_failed=not confirmed and is_quota_error(turn.error),
                detail=None if confirmed else (turn.error or "")[:200],
            )
        )
    return tuple(planned)


def _zeroed_streaks(resets: frozenset[str], wake: Sequence[WakeEvent]) -> frozenset[str]:
    """The projects whose attention count this tick resets before the notices run."""
    return frozenset(
        resets | {event.project_id for event in wake if event.outcome == "confirmed"}
    )


def _send_action(
    notice: Notice,
    orch: SessionSnapshot,
    keys: tuple[str, ...],
    spoken_for: tuple[str, ...],
    anchors: Mapping[str, F1Anchor],
) -> SendNoticeAction:
    """One coordinator send with its cid, message and anchors already decided."""
    return SendNoticeAction(
        notice=notice,
        orch_id=orch.id,
        cid=fact_client_message_id(notice.fact_key),
        message=format_notice_message(notice),
        keys=keys,
        spoken_for=spoken_for,
        anchors=anchors,
    )


def _escalation_action(
    notice: Notice,
    orch: SessionSnapshot,
    streak: int,
    machine: str,
    at: datetime,
    send_if_streak_moved: SendNoticeAction,
) -> EscalateNoticeAction:
    """The escalation a coordinator earned, and the send that replaces it intra-tick."""
    return EscalateNoticeAction(
        notice=notice,
        orch_id=orch.id,
        reason="orch_unresponsive_2_alerts",
        alert=DavidAlert(
            fact_key=timbre_keys.escalation(notice.project_id, at),
            text=escalation_text(machine, notice.project_id, streak),
            kind="escalated_unresponsive",
            project_id=notice.project_id,
        ),
        send_if_streak_moved=send_if_streak_moved,
    )


def _notices_for(
    retention: Retention,
    ledger: Ledger,
    foto: Foto,
    config: "TickConfig",
    zeroed: frozenset[str],
) -> tuple[NoticeAction, ...]:
    """The notices this tick sends, each with everything its delivery needs decided."""
    sessions_by_id = {session.id: session for session in foto.sessions}
    recovery_cids: dict[str, str] = {}
    for hecho in retention.kept:
        prior = ledger.marks.get(hecho.fact_key)
        if prior is not None and prior.status == "pending_send":
            cid = prior.client_message_id or fact_client_message_id(hecho.fact_key)
            recovery_cids[hecho.fact_key] = cid

    actions: list[NoticeAction] = []
    for notice, recovery_cid in plan_notices(retention.kept, recovery_cids):
        if notice.target == "david":
            actions.append(
                NotifyDavidAction(
                    DavidAlert(
                        fact_key=notice.fact_key,
                        text=david_hecho_message(notice.lead, foto.machine),
                        kind=notice.kind_label,
                        project_id=notice.project_id,
                        sticky=KINDS[notice.lead.kind].sticky,
                    )
                )
            )
            continue
        orch = sessions_by_id.get(notice.orchestrator_id or "")
        if orch is None:
            # No live session to address the notice to: it stays quiet, as it always
            # did (`delivery` used to stop at the same lookup).
            continue
        keys = tuple(hecho.fact_key for hecho in notice.facts)
        keys += tuple(
            key for hecho in notice.facts if KINDS[hecho.kind].covers_reports
            for key in retention.covered_f8.get(hecho.session_id or "", ())
        )
        send = _send_action(
            notice,
            orch,
            keys,
            _spoken_for_keys(notice, sessions_by_id),
            _anchors_for(notice, sessions_by_id, orch, foto.captured_at),
        )
        pid = notice.project_id
        streak = 0 if pid in zeroed else ledger.attention.streak(pid)
        escalates = notice.counts_toward_streak and streak >= config.max_unanswered_alerts
        if orch.activity != "idle":
            actions.append(
                DeferNoticeAction(
                    notice=notice,
                    orch_id=orch.id,
                    event_name=(
                        "deferred_active" if orch.activity == "active" else "deferred_not_idle"
                    ),
                    activity=orch.activity,
                )
            )
        elif recovery_cid is not None:
            actions.append(
                RecoverNoticeAction(
                    notice=notice,
                    orch_id=orch.id,
                    cid=recovery_cid,
                    keys=keys,
                    fallback=(
                        _escalation_action(
                            notice, orch, streak, foto.machine, foto.captured_at, send
                        )
                        if escalates
                        else send
                    ),
                )
            )
        elif escalates:
            actions.append(
                _escalation_action(
                    notice, orch, streak, foto.machine, foto.captured_at, send
                )
            )
        else:
            actions.append(send)
    return tuple(actions)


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
        machine=friendly_machine_name(foto.machine),
        default_provider=default_provider,
    )
    resets = frozenset(
        event.fields["project_id"]
        for event in quota.events
        if event.name == "quota_wait_enter"
    )
    blocked = quota.blocked
    # A silenced project gets no provider notice; the decision is made here, like every
    # other hold, so a rehearsal and a real tick answer the same.
    quota_notices = tuple(
        QuotaNotice(
            project_id=notice.project_id,
            fact_key=notice.fact_key,
            text=notice.text,
            suppressed=silence.is_silenced(notice.project_id),
        )
        for notice in quota.notices
    )

    drift = plan_gaps(foto, ledger)
    unreadable = plan_unreadable(foto, ledger, silence, view)
    nonstandard = plan_nonstandard(foto, ledger, silence, view)
    wake = _wake_events(foto, ledger, view, resets, blocked)
    zeroed = _zeroed_streaks(resets, wake)

    f1_baselines, surviving_anchors = resolve_anchors(ledger.f1_anchors, foto, ledger.marks)
    detection = detect(
        foto,
        baseline=ledger.baseline,
        projects=view.processed,
        f1_anchors=f1_baselines,
        config=config.detector,
    )
    baseline, cut_events = ledger.baseline.remember_cuts(detection.hechos)

    retention = retain(
        detection.hechos,
        blocked=blocked,
        nonstandard=nonstandard.held_projects,
        silenced=silence.is_silenced,
        delivered=ledger.marks.delivered,
        quota_back=quota.probes,
    )
    ci_facts = tuple(
        (edge, hecho.fact_key)
        for hecho in detection.hechos
        if (edge := ci_edge(hecho)) is not None
    )

    return Plan(
        view=view,
        quota=quota,
        quota_notices=quota_notices,
        quota_scope=scope,
        wake=wake,
        nonstandard=nonstandard,
        drift=drift,
        unreadable=unreadable,
        notices=_notices_for(retention, ledger, foto, config, zeroed),
        held=retention.held,
        held_ci=detection.held_ci,
        ci_facts=ci_facts,
        baseline=baseline,
        anchors=dict(surviving_anchors),
        hechos_count=len(retention.counted),
        cut_events=tuple(cut_events),
        reports_error=foto.reports_error,
    )
