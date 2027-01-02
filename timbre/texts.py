"""Every Spanish text Timbre sends, in one module.

A text is behaviour: David reads it, and the replay network compares it byte for byte.
Keeping them together means one place to change a word and one place the tests of the
Spanish notices point at. `report_text.py` is not here: it is the `key=value` view in
English, not a message.

The functions take plain values, so this module imports nothing of the tick and can be
read on its own; `ProviderStopKind` is only a type for the editors, and its values are
the `str` comparisons the enum already supports.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from timbre.models import (
    NOTICE_PREFIX,
    GapScope,
    Hecho,
    PendingReport,
    ReadGap,
    SessionSnapshot,
    TurnSnapshot,
    fit_body,
    format_utc_timestamp,
)

if TYPE_CHECKING:  # the enum lives with the quota machine; this module only prints
    from timbre.quota import ProviderStopKind


_FRIENDLY_MACHINES: dict[str, str] = {
    "mac.lan": "MacBook Pro",
    "gons-mac-mini-2.local": "Mac Mini",
    "gons-mac-mini.local": "Mac Mini",
    "gons-mac-mini-2": "Mac Mini",
    "gon-pc": "Gon-PC",
}
MAX_CLOSURE_SUMMARY_LEN = 500

_GAP_REASONS: dict[str, str] = {
    "transient": "Agent Orchestrator tardó demasiado en responder",
    "missing": "una sesión desapareció mientras Timbre la leía",
    "rejected": "Agent Orchestrator rechazó la lectura por permisos",
    "contract": "Agent Orchestrator devolvió una respuesta que Timbre no entiende",
}


def friendly_machine_name(machine: str) -> str:
    return _FRIENDLY_MACHINES.get(machine.strip().lower(), machine)


# -- what David reads ---------------------------------------------------------------


def david_hecho_message(hecho: Hecho, machine: str) -> str:
    friendly = friendly_machine_name(machine)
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
    if hecho.kind == "F11_project_closed":
        return (
            f"Timbre en {friendly}, proyecto {pid}.\n"
            "Encargo cerrado.\n"
            f"Resumen: {hecho.summary}"
        )
    return f"Timbre en {friendly}, proyecto {pid}.\n{hecho.summary}"


def f11_summary(summary: str) -> str:
    """Normalize and cap the coordinator's closing summary for David's Telegram."""
    cleaned = " ".join(summary.split())
    if not cleaned:
        return "Sin resumen."
    if len(cleaned) <= MAX_CLOSURE_SUMMARY_LEN:
        return cleaned
    return cleaned[: MAX_CLOSURE_SUMMARY_LEN - 3] + "..."


def nonstandard_alert(session: SessionSnapshot, machine: str) -> str:
    friendly = friendly_machine_name(machine)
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


def contract_text(
    *,
    machine: str,
    ao_version: str,
    project_id: str | None,
    session_id: str | None,
    stopped: bool,
    follow_up: str,
) -> str:
    """The one «Contrato roto…» text, for a gap and for a stopped global read.

    Both call sites print the same first lines; `stopped` and `follow_up` are the only
    difference, and they keep each warning exactly as it was written.
    """
    friendly = friendly_machine_name(machine)
    middle = (
        "que Timbre no entiende y este ciclo se detuvo."
        if stopped
        else "que Timbre no entiende."
    )
    return (
        f"Timbre en {friendly}.\n"
        f"Contrato roto con Agent Orchestrator {ao_version}: devolvió una respuesta "
        f"{middle}\n"
        f"Proyecto: {project_id or 'sin determinar'}. "
        f"Sesión: {session_id or 'sin determinar'}.\n"
        f"{follow_up} No hace falta que hagas nada si pasa una sola vez; si se repite, "
        f"revisa la versión de Agent Orchestrator en {friendly}."
    )


def gap_contract_text(gap: ReadGap, machine: str, ao_version: str) -> str:
    project = gap.project_ids[0] if gap.project_ids else None
    if gap.scope is GapScope.PROJECT:
        follow_up = "Timbre dejó ese proyecto sin revisar y siguió con los demás proyectos."
    else:
        follow_up = "Timbre ignoró esa sesión y siguió con los demás proyectos."
    return contract_text(
        machine=machine,
        ao_version=ao_version,
        project_id=project,
        session_id=gap.session_id,
        stopped=False,
        follow_up=follow_up,
    )


def stopped_contract_text(
    *,
    machine: str,
    ao_version: str,
    project_id: str | None,
    session_id: str | None,
) -> str:
    """The «Contrato roto…» of a global read that stopped this cycle."""
    return contract_text(
        machine=machine,
        ao_version=ao_version,
        project_id=project_id,
        session_id=session_id,
        stopped=True,
        follow_up="Significa que ese ciclo no pudo revisar el estado; los demás ciclos siguen.",
    )


def unreadable_text(project_id: str, gap: ReadGap, since: datetime, machine: str) -> str:
    friendly = friendly_machine_name(machine)
    session = f" Sesión: {gap.session_id}." if gap.session_id else ""
    reason = _GAP_REASONS.get(gap.fault, "Timbre no pudo leerlo")
    return (
        f"Timbre en {friendly}, proyecto {project_id}.\n"
        f"Timbre no puede revisar este proyecto desde las {since.strftime('%H:%M')} UTC; "
        "los demás proyectos siguen revisándose.\n"
        f"Motivo: {reason}.{session}\n"
        f"Si sigue así, revisa Agent Orchestrator en {friendly}."
    )


def remigrated_text(machine: str) -> str:
    friendly = friendly_machine_name(machine)
    return (
        f"Timbre en {friendly}.\n"
        "El estado interno volvió a la versión 1 después de haberse migrado, así que "
        "Timbre lo migrará otra vez.\n"
        "Qué significa: algún clon o proceso viejo escribió en esa carpeta; no se "
        "repetirán los avisos que ya se entregaron.\n"
        "Si no lo hiciste tú, revisa qué versión de Timbre corre en esa máquina."
    )


def escalation_text(machine: str, project_id: str, streak_count: int) -> str:
    friendly = friendly_machine_name(machine)
    return (
        f"Timbre en {friendly}, proyecto {project_id}.\n"
        f"El coordinador no respondió después de {streak_count} avisos seguidos. "
        f"Pausé las alertas de este proyecto. "
        f"Revisa Agent Orchestrator en {friendly} y reactívalo con timbre silence rm {project_id}."
    )


def state_corruption_text(machine: str, path: Path) -> str:
    friendly = friendly_machine_name(machine)
    return (
        f"Timbre en {friendly}.\n"
        f"El archivo interno {path.name} está dañado y Timbre se detuvo para no repetir avisos.\n"
        "Qué significa: en esa máquina el timbre no puede llevar la cuenta de avisos hasta que "
        "el archivo se repare.\n"
        f"Hace falta que alguien borre o repare {path} y vuelva a arrancar el timbre."
    )


def rules_synced_notice(path: Path) -> str:
    return (
        f"{NOTICE_PREFIX}Reglas del coordinador actualizadas: lee entero {path} y aplícalas "
        "desde ahora; reemplazan las reglas Timbre que recibiste al arrancar."
    )


# -- what a provider stop promises ---------------------------------------------------


def format_vancouver_hhmm(instant: datetime) -> str:
    """Format an instant as HH:MM in Vancouver (America/Vancouver, UTC-7 on 2026-11-23)."""
    try:
        from zoneinfo import ZoneInfo

        local = instant.astimezone(ZoneInfo("America/Vancouver"))
    except Exception:
        local = instant.astimezone(timezone(timedelta(hours=-7)))
    return local.strftime("%H:%M")


def entry_text(
    *,
    kind: "ProviderStopKind",
    project_id: str,
    machine_name: str,
    provider: str | None,
    default_provider: str | None = None,
    resume_at: datetime | None,
    now: datetime,
) -> str:
    """The one notice David gets when a project enters a provider wait.

    `provider` is the account the error text named, which is certain. A session can
    be spawned with a model of its own, so the project default is context, never a
    claim about which account is empty: sending David to top up the wrong one costs
    a top-up and leaves the project stopped.
    """
    if kind == "quota_with_time" and resume_at is not None and resume_at > now:
        hour = format_vancouver_hhmm(resume_at)
        return (
            f"Se acabó la cuota en {project_id} (Timbre en {machine_name}).\n"
            f"Retomo solo a las {hour} Vancouver. No necesitas hacer nada."
        )
    if kind == "balance":
        if provider is not None:
            return (
                f"Se acabó el saldo en {provider} para {project_id} "
                f"(Timbre en {machine_name}).\n"
                "Recarga saldo; retomo solo cuando haya. No necesitas hacer nada más."
            )
        hint = (
            f"Proveedor por defecto del proyecto: {default_provider}. "
            if default_provider is not None
            else ""
        )
        return (
            f"Se acabó el saldo en {project_id} (Timbre en {machine_name}).\n"
            f"{hint}Recarga saldo; retomo solo cuando haya. No necesitas hacer nada más."
        )
    return (
        f"Se paró el proveedor en {project_id} (Timbre en {machine_name}).\n"
        "No sé cuándo vuelve; pruebo cada 15 min. No necesitas hacer nada."
    )


def probe_summary(kind: "ProviderStopKind", provider: str | None) -> str:
    """What the coordinator is told on each touch while the project is held."""
    who = provider or "el proveedor"
    if kind == "quota_with_time":
        return (
            "volvió la cuota. Revisa los trabajadores con turno fallido y "
            "reanúdalos con ao send; luego sigue el plan."
        )
    if kind == "balance":
        return (
            f"puede que ya haya saldo en {who}. Revisa los trabajadores con turno "
            "fallido y reanúdalos con ao send, sin cambiar de modelo; luego sigue el plan."
        )
    return (
        "prueba si el proveedor ya responde. Revisa los trabajadores con turno "
        "fallido y reanúdalos con ao send, sin cambiar de modelo; luego sigue el plan."
    )


# -- what the coordinator reads ------------------------------------------------------

_F1_ACTION = (
    "Lee el último reporte: ao session get {session} --transcript 20. "
    "Si dejó un lote en segundo plano, pídele vigilarlo dentro del turno y "
    "reportar al acabar (no esperes sin turno). "
    "Si llegan reportes viejos, compáralos con el estado actual."
)

_F6_ACTION = (
    "Lee el estado real: ao session get {session} --transcript 60. "
    "Si ya terminó, sigue el plan; si no, reanúdalo con ao send "
    "o reinícialo con ao spawn, sin cambiar de modelo."
)

_F7_ACTION = (
    "Revisa qué alcanzó a hacer: ao session get {session} --transcript 20. "
    "Si el trabajo quedó a medias, reanúdalo con ao send o reinícialo sin cambiar de modelo."
)

_F8_ACTION = (
    "Lee el último reporte: ao session get {session} --transcript 20. "
    "Compáralo con el estado actual y sigue el plan desde ahí."
)

_F9_ACTION = (
    "Trabajador nuevo; lee su encargo: ao session get {session} --transcript 40. "
    "Si lo lanzaste tú y ya cumple la Compuerta de plan, no hagas nada; si no, "
    "adóptalo y aplícale la Compuerta de plan antes de que siga programando."
)

_F10_ACTION = (
    "Lee qué alcanzó a hacer: ao session get {session} --transcript 20. "
    "Reanúdalo con ao send o lanza su relevo con ao spawn, sin cambiar de modelo."
)

_F12_ACTION = (
    "Lee en qué anda: ao session get {session} --transcript 40. Si avanza o espera una "
    "prueba larga, no hagas nada; si da vueltas en lo mismo, cámbiale el enfoque con ao send."
)

_REVIEW_ACTION = "Lanza otra con ao review trigger {worker} --rerun o con otro revisor."

# F2a carries `passing` or `none`, F2b `passing` or `failing`, F3a `cancelled` or
# `failed`, F3b `running` or `pending`: the detector never emits any other.
# Without CI the global rules allow the merge once the real test output is in the PR.
_APPROVED = {
    "passing": (
        "PR #{pr} aprobado sobre {short} con CI en verde. "
        "Intégralo con gh pr merge {pr} --merge --match-head-commit {sha}."
    ),
    "none": (
        "PR #{pr} aprobado sobre {short} y no tiene CI. Pega en el PR la salida real de las "
        "pruebas e intégralo con gh pr merge {pr} --merge --match-head-commit {sha}."
    ),
}
# Each phrase is as long as the English one it replaced: an F2b shares its notice
# with the worker's F1, and the length decides where that notice splits and so the
# client_message_id it goes out under.
_CI_DONE = {"passing": "con éxito", "failing": "con fallo"}
_REVIEW_ENDED = {"cancelled": "se canceló", "failed": "falló"}
_REVIEW_WAITING = {"running": "en curso", "pending": "pendiente"}


def f1_summary(session_id: str, idle_seconds: float) -> str:
    return f"{int(idle_seconds)}s sin actividad. " + _F1_ACTION.format(session=session_id)


def f7_summary(session_id: str, cut_at: datetime) -> str:
    return (
        f"AO cortó el turno de {session_id} por falta de respuesta "
        f"(falló {format_utc_timestamp(cut_at)}). " + _F7_ACTION.format(session=session_id)
    )


def f6_summary(
    project_id: str,
    session_id: str,
    stalled_seconds: int,
    since: datetime,
    *,
    from_transcript: bool,
    step: str | None,
    unknown_progress: bool,
) -> str:
    """Build the F6 notice so the action survives the message cap undamaged.

    The glimpsed last step is the only variable part: it shrinks to whatever the
    rest of the notice leaves, so no listener ever receives a cut-off action.
    """
    silence = "sin salida visible" if unknown_progress else "sin avance"
    if step is not None:
        viewed = step
    elif unknown_progress:
        viewed = "no puedo saber si avanza"
    else:
        viewed = "ninguna salida desde que empezó el turno"
    label = "última entrada" if from_transcript else "empezó el turno"
    head = (
        f"{session_id} lleva {stalled_seconds}s {silence} "
        f"({label} {format_utc_timestamp(since)}; último paso: "
    )
    return fit_body(
        "F6_worker_hung",
        project_id,
        head,
        " ".join(viewed.split()),
        f"). {_F6_ACTION.format(session=session_id)}",
        min_room=12,
        fallback="sin detalle",
    )


def f8_summary(
    project_id: str,
    session_id: str,
    reports: tuple[PendingReport, ...],
) -> str:
    """Build the F8 notice, keeping the action whole under the message cap."""
    newest = max(reports, key=lambda report: (report.created_at, report.id))
    when = format_utc_timestamp(newest.created_at.replace(microsecond=0))
    if len(reports) == 1:
        head = f"{session_id} dejó un reporte sin entregar ({when}). "
    else:
        head = (
            f"{session_id} dejó {len(reports)} reportes sin entregar "
            f"(el último {when}). "
        )
    return fit_body(
        "F8_worker_report", project_id, "", head, _F8_ACTION.format(session=session_id)
    )


def f9_summary(session_id: str) -> str:
    return _F9_ACTION.format(session=session_id)


def f10_summary(project_id: str, session_id: str, turn: TurnSnapshot) -> str:
    """Build the F10 notice, keeping the action whole and shrinking only the error.

    A turn that failed carries the provider error, which is the one part worth
    trimming. A completed turn without a reply has no flexible part: the notice is
    its fixed text plus the action.
    """
    ended_at = turn.ended_at
    when = format_utc_timestamp(ended_at)
    action = _F10_ACTION.format(session=session_id)
    if turn.state == "failed" and turn.error:
        head = f"El último turno de {session_id} falló ({when}; error: "
        return fit_body(
            "F10_worker_dead",
            project_id,
            head,
            " ".join(turn.error.split()),
            f"). {action}",
            min_room=12,
            fallback="sin detalle",
        )
    if turn.state == "failed":
        return f"El último turno de {session_id} falló ({when}) sin respuesta. {action}"
    return f"El último turno de {session_id} terminó sin respuesta propia ({when}). {action}"


def f12_summary(session_id: str, seconds: float, since: datetime) -> str:
    return (
        f"{session_id} lleva {int(seconds // 60)} min activo sin subir nada "
        f"(desde {format_utc_timestamp(since)}). " + _F12_ACTION.format(session=session_id)
    )


def f2a_summary(pr_number: int, head_sha: str, ci_state: str) -> str:
    return _APPROVED[ci_state].format(pr=pr_number, short=head_sha[:8], sha=head_sha)


def f3a_summary(run_id: str, pr_number: int, status: str, worker_id: str) -> str:
    return (
        f"La revisión {run_id} del PR #{pr_number} {_REVIEW_ENDED[status]}. "
        + _REVIEW_ACTION.format(worker=worker_id)
    )


def f3b_summary(
    run_id: str,
    pr_number: int,
    stalled_seconds: int,
    status: str,
    worker_id: str,
) -> str:
    return (
        f"La revisión {run_id} del PR #{pr_number} lleva {stalled_seconds}s "
        f"{_REVIEW_WAITING[status]} sin veredicto. "
        + _REVIEW_ACTION.format(worker=worker_id)
    )


def f2b_summary(pr_number: int, head_sha: str, ci_state: str) -> str:
    return f"PR #{pr_number} en {head_sha[:8]}: CI terminó {_CI_DONE[ci_state]}"


def f5_summary(last_move: datetime) -> str:
    return (
        "2 h sin avance: revisa trabajadores y sigue el plan "
        f"(sin movimiento desde {format_utc_timestamp(last_move)})"
    )
