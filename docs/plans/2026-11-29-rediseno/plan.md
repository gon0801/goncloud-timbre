# Plan de rediseño y limpieza de goncloud-timbre

Base: `main` en `c46fabe`. Suite base: 316 pruebas verdes en 1.3 s (`python3 -m unittest discover -s tests -q`,
corrida el 2026-11-29). Todo lo que este plan afirma del código actual se leyó o se ejecutó; las cifras de tamaño
futuro y de tiempo son **estimaciones** y van marcadas así.

**Cómo se hizo.** Tres modelos diseñaron el plan por separado con el mismo encargo (arena): candidato 1 y 3 en
Opus, candidato 2 en Sonnet. Se eligió como base el candidato 3 y se le injertaron a mano piezas de los otros dos;
la nota de síntesis (§12) dice qué viene de dónde y qué se rechazó. Fable no participó en el diseño: es el revisor
independiente de este plan (§13). Este PR no trae código de producción: solo este documento y los scripts de
evidencia en `evidencia/` (`python3 docs/plans/2026-11-29-rediseno/evidencia/<script>.py` desde la raíz).

## 0. Resumen

La forma elegida separa dos memorias que hoy están mezcladas:

1. **Línea base reconocida** (`Baseline`): contra qué compara el detector los hechos de borde (F9 sesión nueva,
   F2b CI terminado, F7 corte de turno). Sustituye a la foto adulterada de `last_foto.json`, a
   `pending_cuts` y a `_unannounced_workers`. Avanza con **una** regla en **una** función.
2. **Libro de entregas** (`Ledger`): qué se entregó, qué está en vuelo, qué espera reintento, a quién se espera.
   Un dueño tipado por pieza; nadie fuera de `ledger.py` toca diccionarios del estado.

Alrededor: un único cliente de AO con **una** tabla de clasificación de fallos (B3), una lectura que aísla
proyectos y sesiones en vez de abortar (B1), una alerta de contrato roto con clave por plantilla de comando sin
ids (B2), la cuota como máquina de estados pura, y el tick partido en `decide()` puro + ejecución sobre un
`Outlet` real o de ensayo (el dry-run deja de ser 19 ramas).

### Lo que comprobé y dónde el contexto se queda corto

- B1, B2, B3: reproducidos con `evidencia/b1_b2_b3.py` (salida: `cli_contract_error` en los casos B-E, 2 Telegram en F,
  `DaemonOffline` contra `CliContractError` en G).
- B2, precisión: la clave es `cli_drift:{machine}:{ao_version}:{command}` y lo que mete el id es `command`, el
  texto concreto (`ao review ls beta-1 --json`). Para `ao session ls` la clave no lleva id: ahí ya suena una vez
  por versión. El arreglo es usar la **plantilla** del comando, no el argv.
- **B4 (nuevo, comprobado)**: con `unanswered_streak` ya en 2, dos avisos del mismo proyecto en un tick mandan
  **dos** Telegram de escalada (`escalated_unresponsive` ×2). Script: `evidencia/b4.py` (salida: `telegrams: 2`).
  Causa: `silence.add` ocurre dentro del bucle pero el silencio se filtró antes del bucle, y `esc_key` no se
  consulta antes de notificar. Fuera de B1-B3, así que va en su propio PR aprobado por David (§7, PR-B4).
  Lo encontraron por separado los candidatos 2 y 3.
- **B5 (nuevo, comprobado, candidato 1)**: si un tick muere y su PID lo reutiliza otro proceso vivo, `PidLock`
  responde `busy` para siempre: `_existing_lock_is_stale` devuelve `False` siempre que el PID esté vivo, sin mirar
  la edad. Script: `evidencia/b5_b6.py` (salida: `PID reused, 1h old lock -> acquired: False`). Lo arregla el
  candado del SO (PR9).
- **B6 (nuevo, comprobado, candidato 1)**: si `last_foto.json` no se puede leer, `load_last_foto` devuelve `None`,
  el detector no emite F9 y `_unannounced_workers` devuelve vacío: el trabajador nuevo queda como conocido y su F9
  se pierde sin rastro. Script: `evidencia/b5_b6.py` (salida: `F9 sends = 0` con la foto dañada, `1` sana). Lo
  arregla que la línea base viva dentro de `state.json`, que falla cerrado (PR5).
- **B7 (nuevo, candidato 2)**: `gh pr list` no lleva `--limit` y su tope por defecto es 30 (confirmado en
  `gh pr list --help`: `default 30`). Un repo con más de 30 PR abiertos se trunca en silencio y los PR de más se
  ven como cerrados (F2b y F5 sobre datos incompletos). No se ejecutó contra un repo real con más de 30.
- Correcciones al contexto de partida (comprobadas por los tres candidatos): `notified_nonstandard` **no** duplica
  `sent_keys` (`sent_keys` se poda a los 7 días, `notified_nonstandard` nunca; borrarlo reabriría el aviso de una
  sesión que espera más de 7 días); `QuotaWait.tz_label` sí se observa (campo `tz` de los eventos de cuota), aunque
  es derivable.
- `ignored_failed_turns` nunca se poda (crece por proyecto). No cambia avisos; queda como P2 (§11).
- Issue #17 abierto (P2): el ancla F1 toma la hora de la foto como hora del envío del F9. El modelo nuevo lo
  vuelve arreglable en un PR aparte (§7, PR-17).
- Eventos armados a mano en `dispatch.py`: cuento 47 literales `"event":` (el contexto dice 46; da igual).
- El `state.json` vivo de esta máquina (MacBook Pro) tenía 162 `sent_keys` al leerlo (167 al verificar este plan), todos `sent`; prefijos f8 60, f9 45,
  f2b 27, f1 10, f2a 5, `rate_cap` 5, f3b 3, `escalate_cap` 2 (prefijo que el código actual ya no produce), f4,
  `cli_drift`, `quota_enter`, `nonstd`, f3a; 2 entradas F9 con `f1_baseline`. `pending_cuts`, `covered_idle`,
  `quota_wait` y `pending_david_alerts` vacíos. La migración tiene que aceptar prefijos que ya no existen.
- No tengo acceso al `state.json` de Gon-PC ni de la Mac Mini: el PR0 trae copias redactadas (§7).

---

## 1. Trazado del sistema actual

Flujo de un tick hoy (`run_tick`, `dispatch.py:1492`, 933 líneas): candado `PidLock` → cargar `state.json` y
`silence.json` → reintentar Telegram (fase 1) → `read_foto` (444 líneas, aborta el tick entero ante cualquier
sesión rara) → alertas de actividad no estándar → reintentar Telegram de cuota (fase 2) → `_apply_quota_waits`
(240 líneas, con una lectura de `ao project get` metida en medio) → reintentar F5 (fase 3) → confirmar
despertares → `detect_with_held(prev_foto, curr_foto, f1_baselines=_f1_baselines(...))`, donde `_f1_baselines`
**muta** el estado mientras arma la entrada → `_remember_cuts` (fabrica Hechos F7 en dispatch) → 4 filtros
copiados → planificar avisos → bucle de envío (write-ahead, recover-only, tope horario muerto, escalada) →
`_finalize_quota_backs` → `_merge_last_foto` (foto adulterada) → guardar foto y estado por separado.

Quién escribe y quién lee cada pieza de estado hoy:

| Pieza | Escriben | Leen |
| --- | --- | --- |
| `sent_keys` (dict sin tipo, 9 campos posibles) | `_send_or_queue_david`, `_retry_pending_david_alerts`, `run_tick` (5 sitios), `_f1_baselines` (borra/añade), `cleanup` | `run_tick`, `_remember_cuts`, `_unannounced_workers`, `_f1_baselines`, `_finalize_quota_backs` |
| `pending_david_alerts` | `_send_or_queue_david`, `_retry_pending_david_alerts` | `_has_pending_alert` (4 sitios) |
| `last_alert_check`, `unanswered_streak` | `run_tick` (3 sitios), `_apply_quota_waits`, `cli silence rm` | `run_tick` |
| `quota_wait` | `_apply_quota_waits`, `_finalize_quota_backs`, `_notify_quota_entry` | los mismos |
| `ignored_failed_turns` | `_apply_quota_waits` | `_apply_quota_waits` |
| `notified_nonstandard` | `_alert_nonstandard_session`, `_retry_pending_david_alerts` | `_alert_nonstandard_session` |
| `pending_cuts` | `_remember_cuts` | `_remember_cuts` |
| `covered_idle` (mapa + campo en `sent_keys`) | `run_tick` (2 sitios), `cleanup` | `_is_covered_idle`, `run_tick` |
| `hourly_sends` | `run_tick`, `_notify_quota_entry`, `cleanup` | solo el tope que vale 0 |
| `last_foto.json` | `_merge_last_foto` con datos de 6 sitios (`deferred_ci_prs`) | detector (como "foto anterior") |
| `silence.json` | CLI `silence add/rm`, escalada en `run_tick` | `run_tick` |

Consumo real de la foto anterior en el detector (lo verifiqué): solo `prev_session_ids` (F9) y el `ci_state`
de los PR abiertos de la foto anterior (F2b). Nada más. Esto decide el diseño: lo que el detector necesita del
pasado cabe en un tipo pequeño, no en una foto.

Las tres memorias de entrega y su regla real (medida leyendo el código):

| Hecho de borde | Mecanismo hoy | Se conserva mientras | Se consume cuando |
| --- | --- | --- | --- |
| F9 | sesión escondida de la foto guardada | el F9 no está `sent` (cualquier motivo: silencio, cuota, ocupado, error) | se entrega, o el trabajador termina |
| F2b | `ci_state` reescrito a `pending` en la foto guardada | lo retuvo el detector, o se difirió (no estándar, ocupado, error de envío, recover transitorio), o el proyecto está en cuota / fuera de `--only-project` / con `gh` caído | se entrega, ya estaba entregado, **proyecto silenciado o escalado en ese tick** |
| F7 | `pending_cuts` | no está `sent` y tiene ≤ 900 s | se entrega o caduca |

La diferencia de F2b bajo silencio respecto a F9 y F7 es real y se conserva tal cual (está en una tabla de datos,
§3.5); David aprobó unificarla en el PR-F2b (§11).

---

## 2. Dos formas para la arquitectura objetivo

### Forma A: "Bandeja única de hechos"

Todo hecho detectado entra en una bandeja persistente (`Outbox`) con su `Hecho` completo; la entrega la vacía.
El detector compara contra la foto **real** anterior y no guarda memoria. Cada clase registra un
`still_valid(entry, foto) -> Hecho | None` que revalida lo pendiente en cada tick.

```python
@dataclass(frozen=True, slots=True)
class OutboxEntry:
    hecho: Hecho
    first_seen: datetime
    attempts: int
    status: Literal["pending", "pending_send", "sent"]

class Outbox:                                    # dueño de todo lo pendiente y lo enviado
    def admit(self, hechos: Iterable[Hecho]) -> None
    def due(self, foto: Foto) -> tuple[Hecho, ...]   # revalida con REVALIDATORS[kind]
    def begin(self, keys, cid, orch) -> None
    def confirm(self, keys) -> None

REVALIDATORS: dict[FactKind, Callable[[OutboxEntry, Foto], Hecho | None]]
def detect(prev: Foto | None, curr: Foto) -> tuple[Hecho, ...]      # sin memoria
```

Módulos: `reader`, `detector`, `outbox`, `sender`, `quota`, `tick`. Dueños: `Outbox` (pendiente + enviado),
`Quota` (esperas), `Attention` (racha).

### Forma B: "Línea base reconocida + libro de entregas" (elegida)

El detector recibe la foto real actual, la `Baseline` (lo que ya se le dijo al coordinador para los hechos de
borde) y las anclas F1. Solo él crea Hechos de actividad; la cuota crea los suyos en una función pura. La
memoria de entrega vive en un `Ledger` con un dueño por pieza. La línea base avanza con una sola regla:
**la evidencia de un hecho de borde se conserva mientras ese hecho no se haya entregado ni descartado, y un
proyecto que este tick no se procesó no avanza**.

```python
def detect(foto: Foto, *, baseline: Baseline, projects: frozenset[str] | None = None,
           f1_anchors: Mapping[str, datetime] | None = None,
           config: DetectorConfig = DetectorConfig()) -> Detection
def decide(foto: Foto, ledger: Ledger, silence: SilenceStore, config: TickConfig,
           *, default_provider: ProviderLookup) -> Plan          # sin efectos
def execute(plan: Plan, ledger: Ledger, outlet: Outlet, tel: Telemetry, config: TickConfig) -> Outcome
```

### Comparación y elección

| Criterio | Forma A (bandeja) | Forma B (línea base + libro) |
| --- | --- | --- |
| Un dueño por pieza | Sí (Outbox) | Sí (`Baseline` en ledger, `Marks`, `AlertQueue`, `Attention`, `QuotaBook`) |
| Una forma por tarea | No: la revalidación por clase vuelve a ser 3 casos especiales (F2b tiene que recalcular cabeza y estado de CI = re-detectar fuera del detector) | Sí: la revalidación es el propio detector comparando contra la línea base |
| Comportamiento igual | No. Pierde la línea base congelada de proyectos en cuota o fuera de `--only-project`: un PR que estaba `passing` antes de la cuota, pasa a `pending` y vuelve a `passing` durante la espera, hoy no avisa y con A avisaría. Lo mismo con `--only-project` sin dry-run | Sí, por construcción: `Baseline.advance` reproduce `_merge_last_foto` + `_unannounced_workers` + `_remember_cuts` con tipos |
| Qué sabe quien llama | El emisor tiene que saber qué clases son de borde y cuáles de nivel | El emisor no sabe nada de bordes; entrega o difiere y lo dice |
| Migración | Hay que inferir entradas de bandeja a partir de sesiones escondidas y PR reescritos: ambiguo (una sesión ausente de `last_foto` puede ser nueva o escondida) | Directa: `last_foto.json` fusionado **es** la línea base; se copia campo por campo |
| Complejidad que se borra | Mueve la complejidad a los revalidadores | Borra `_merge_last_foto`, `_unannounced_workers`, `_remember_cuts`, `_is_covered_idle`, `deferred_ci_prs` de 6 sitios |

Elijo **B**. La razón decisiva: en A la memoria de F2b no se puede expresar sin re-detectar, así que el parche
se repetiría con otro nombre; en B la memoria de borde es la entrada natural del detector y desaparece la foto
adulterada sin cambiar qué se envía.

---

## 3. Arquitectura elegida en detalle

### 3.1 Módulos, responsabilidad y estado del que son dueños

| Módulo | Responsabilidad | Dueño de | Tamaño estimado |
| --- | --- | --- | --- |
| `models.py` | Foto y snapshots, `Hecho` (+`pr_number`), `ReadGap`, `NOTICE_PREFIX`, `MAX_NOTICE_LEN`, `GH_PR_FIELDS`, tiempos | valores, nada persistente | 520 |
| `keys.py` | una función por clase que arma su `fact_key` (literales copiados tal cual), `client_message_id` | formato de claves | 90 |
| `guard.py` | allowlist, **único** `subprocess`, `ActionGuard` (antes en dispatch) | capacidades | 540 |
| `ao.py` | `AoClient`: ejecutar → clasificar (**una** tabla) → JSON; plantillas de comando | clasificación de fallos de AO | 280 |
| `lector.py` | `read_foto`: arma la Foto con huecos por proyecto/sesión; caché de repos | `repo_cache.json` | 850 |
| `detector.py` | `detect`: una función por regla, una fábrica de Hecho, re-emite cortes recordados | — | 620 |
| `quota.py` | clasificador + `QuotaWait` + `step()` y `after_probes()` puros | `quota_wait`, `ignored_failed_turns` (`QuotaBook`) | 520 |
| `ledger.py` | `Ledger`: `Marks`, `AlertQueue`, `Attention`, `Baseline`, anclas F1; carga, migración v1→v2, exportación v2→v1 | `state.json` | 600 |
| `decide.py` | `View`, filtros con motivo, planificación de avisos (agrupar, partir, cubrir), `decide()` | — | 380 |
| `delivery.py` | ejecutar el `Plan`: `RealOutlet`/`DryOutlet`, write-ahead, recover-only, escalada, Telegram | — (usa la API del ledger) | 480 |
| `tick.py` | `run_tick` (≤ 120 líneas), `TickConfig`, `TickReport` | — | 260 |
| `store.py` | escritura atómica, JSONL, `Telemetry`, `OsLock`, `SilenceStore`, carga con alerta de corrupción | `silence.json`, candado, marcador de corrupción, `events.jsonl` | 300 |
| `rules.py` | check/sync de reglas vía `AoClient` | `reglas/*.json` | 430 |
| `cli.py` | argparse con padres comunes; `detect` usa `decide()` | — | 760 |
| `autostart.py`, `source.py` | sin cambios salvo el valor por defecto `runner=run_subprocess` de `autostart.py` (líneas 132 y 218), que pasa a `None` cuando se borra `run_subprocess` | — | 266, 90 |

`dispatch.py` desaparece. `rules.py` deja de importar dispatch (importa `guard.ActionGuard` y `keys`).

Dirección de dependencias (sin ciclos): `models, keys` ← `guard` ← `ao` ← `lector`; `models, keys, quota` ←
`detector`; `ledger` ← `decide` ← `delivery` ← `tick` ← `cli`; `store` lo usan `ledger`, `lector`, `tick`, `cli`.

### 3.2 Tipos y firmas clave (esqueleto, sin implementar)

```python
# models.py (lo nuevo o lo que cambia)
NOTICE_PREFIX = "[TIMBRE] "                 # única fuente; guard y decide lo importan
MAX_NOTICE_LEN = 400
GH_PR_FIELDS = "number,state,headRefOid,updatedAt,statusCheckRollup"   # guard y lector

class GapScope(str, Enum):
    PROJECT = "project"   # el proyecto no se procesa este tick; su memoria queda congelada
    PRS = "prs"           # sus PR no se conocen; su línea base de PR queda congelada
    REPORTS = "reports"   # ao.db ilegible; F8 ciego este tick

@dataclass(frozen=True, slots=True)
class ReadGap:
    """Algo que la lectura no vio; nadie concluye nada de su ausencia."""
    scope: GapScope
    command: str                       # plantilla: "ao review ls <session> --json"
    fault: str                         # AoFault.value o "gh"
    detail: str
    project_ids: tuple[str, ...] = ()
    session_id: str | None = None

@dataclass(frozen=True, slots=True)
class Foto:
    schema_version: int
    machine: str
    ao_version: str
    captured_at: datetime
    projects: tuple[ProjectInfo, ...]
    sessions: tuple[SessionSnapshot, ...]
    reviews: tuple[ReviewSnapshot, ...]
    open_prs: tuple[PrSnapshot, ...]
    pending_reports: tuple[PendingReport, ...] = ()
    gaps: tuple[ReadGap, ...] = ()     # reemplaza gh_errors, failed_gh_repos, reports_error
    def unread_projects(self) -> frozenset[str]: ...
    def pr_blind_projects(self) -> frozenset[str]: ...
    def unreadable_session_ids(self) -> frozenset[str]: ...
    # from_dict acepta las fotos viejas (gh_errors/failed_gh_repos/reports_error -> gaps) para los fixtures

@dataclass(frozen=True, slots=True)
class Hecho:
    kind: FactKind
    project_id: str
    target: FactTarget
    orchestrator_id: str | None
    fact_key: str
    detected_at: datetime
    summary: str
    session_id: str | None = None
    event_at: datetime | None = None
    pr_number: int | None = None       # F2a, F2b, F3: adiós a _extract_f2_ci_pr
```

```python
# keys.py: cada literal copiado de c46fabe; una prueba fija cada uno con un valor literal
def f1(pid: str, sid: str, idle_at: datetime) -> str      # "f1:{pid}:{sid}:{ts}"
def f2a(pid: str, pr: int, head: str) -> str              # "f2a:{pid}:pr{n}:{head}"
def f2b(pid: str, pr: int, head: str, ci: CiState) -> str # "f2b:{pid}:pr{n}:{head}:{ci}"
def f3a(pid: str, pr: int, run_id: str) -> str
def f3b(pid: str, pr: int, run_id: str) -> str
def f4(pid: str, orch: str, updated_at: datetime) -> str
def f5(pid: str, last_move: datetime, bucket: int, *, to_orch: bool) -> str   # f5 / f5o
def f6(pid: str, sid: str, since: datetime) -> str
def f7(pid: str, sid: str, turn_id: str) -> str
def f8(pid: str, sid: str, report_id: str) -> str
def f9(pid: str, sid: str) -> str
def quota_probe(pid: str, source_turn: str, seq: int) -> str   # "qback:..."
def quota_enter(pid: str, source_turn: str) -> str
def drift(machine: str, ao_version: str, template: str) -> str # B2: plantilla, sin ids
def unreadable(machine: str, pid: str, since: datetime) -> str  # "unreadable:{machine}:{pid}:{ts}" (§3.4)
def nonstandard(machine: str, session: SessionSnapshot) -> str
def escalation(pid: str, at: datetime) -> str
def client_message_id(notice_key: str) -> str                  # sha256(...)[:24], igual que hoy
```

```python
# ao.py
class AoFault(str, Enum):
    OFFLINE = "offline"       # daemon o binario inalcanzable: el tick se detiene, nada se marca
    TRANSIENT = "transient"   # timeout, interrupción, ocupado, 429/5xx: se reintenta el próximo tick
    MISSING = "missing"       # el objeto desapareció entre el listado y la lectura (carrera)
    REJECTED = "rejected"     # 401/403/permiso: se detiene esa lectura, nada se marca perdido
    CONTRACT = "contract"     # respondió en una forma que Timbre no conoce

@dataclass(frozen=True, slots=True)
class AoError:
    fault: AoFault
    command: str              # plantilla, nunca el argv con ids
    detail: str

def classify(result: CmdResult, *, item_scoped: bool) -> AoFault | None:
    """La única tabla: 124 y STATUS_CONTROL_C_EXIT -> TRANSIENT; 126/127 y textos de daemon caído ->
    OFFLINE; 'not found' en lecturas de un objeto -> MISSING; 401/403/permission -> REJECTED;
    429/5xx/'database is locked' -> TRANSIENT; cualquier otro rc != 0 -> CONTRACT; rc 0 -> None."""

TRANSIENT_ITEM_LIMIT = 3   # 3 lecturas por ítem TRANSIENT en un mismo tick -> DaemonOffline (injerto C2).
                           # La relectura opcional sin tope (lector.py:1077-1108) no cuenta (nota 14).

class AoClient:
    """Cuenta los TRANSIENT por ítem del tick. Al tercero, `read` devuelve AoError(OFFLINE): con el daemon
    colgado, seguir leyendo sumaría 10 s por sesión (objeción del candidato 1), y parar al primero devolvería el
    aborto total de B1 por una sola sesión lenta."""
    def __init__(self, runner: CommandRunner | None, ao_bin: str, timeout: float) -> None: ...
    @property
    def version(self) -> str: ...                      # memo; una sola regex semver (la de lector)
    def read(self, template: str, args: Sequence[str], *, item_scoped: bool = False) -> Any | AoError: ...
    def send(self, argv: list[str]) -> CmdResult: ...  # scope "send"; el argv lo arma ActionGuard
    def set_config(self, argv: list[str]) -> dict[str, Any] | AoError: ...   # scope "rules_sync"
    def default_provider(self, pid: str, role: str) -> str | None: ...       # antes en dispatch

def as_stop(err: AoError, ao_version: str) -> DaemonOffline | CliContractError: ...
```

```python
# ledger.py
@dataclass(frozen=True, slots=True)
class Mark:                                  # registro de entrega de un fact_key (antes sent_keys[k])
    status: Literal["pending_send", "sent"]
    updated_at: datetime
    target: FactTarget | None = None
    kind: str | None = None
    client_message_id: str | None = None
    orch_id: str | None = None
    covered: tuple[str, ...] = ()            # pending_send: todas las claves del aviso
    spoken_for: tuple[str, ...] = ()         # claves F1 que un corte cubre al confirmarse (antes covered_idle)
    recover_failures: int = 0
    sticky: bool = False                     # avisos de actividad no estándar: no caducan (antes notified_nonstandard)
    anchor: F1Anchor | None = None           # ancla F1 en vuelo entre begin y confirm/recuperación (nota 6)
    extra: Mapping[str, Any] = field(default_factory=dict)   # campos desconocidos (p. ej. `nota` de Gon-PC), se reescriben tal cual
    # Carga tolerante (nota 4): `status` y `updated_at` ausentes se aceptan; sin `updated_at` no se poda, como hoy.

class Marks:                                 # único escritor de sent_keys
    def delivered(self, key: str) -> bool: ...
    def recovery_cid(self, key: str) -> str | None: ...
    def begin(self, keys: Sequence[str], *, cid: str, orch_id: str,
              spoken_for: Sequence[str], at: datetime) -> None: ...
    def confirm(self, keys: Sequence[str], *, cid: str, orch_id: str, at: datetime) -> None: ...
    def confirm_recovered(self, keys: Sequence[str], *, cid: str, orch_id: str, at: datetime) -> None: ...
    def recover_failed(self, keys: Sequence[str], *, cid_not_found: bool) -> bool: ...  # True: se rinde
    def record_david(self, key: str, *, kind: str, at: datetime, sticky: bool = False) -> None: ...
    def prune(self, now: datetime) -> None: ...      # 7 días por updated_at; los sticky no

class AlertPhase(Enum):
    EARLY = 1          # antes de leer AO: todo lo que no depende del estado actual
    AFTER_FOTO = 2     # quota_wait: solo con coordinador vivo en el proyecto
    AFTER_QUOTA = 3    # F5: se descarta si el proyecto está en espera de cuota

@dataclass(frozen=True, slots=True)
class QueuedAlert:
    fact_key: str
    text: str
    queued_at: datetime
    kind: str
    project_id: str | None
    sticky: bool = False                     # al entregarse desde la cola fija la marca sticky (nota 21)

class AlertQueue:                            # antes pending_david_alerts + 3 llamadas con filtros
    PHASE_BY_KIND: ClassVar[Mapping[str, AlertPhase]] = {
        "quota_wait": AlertPhase.AFTER_FOTO, "F5_stalled_2h": AlertPhase.AFTER_QUOTA}
    def queued(self, key: str) -> bool: ...
    def push(self, alert: QueuedAlert) -> None: ...
    def due(self, phase: AlertPhase, ctx: RetryContext) -> RetryBatch: ...   # a enviar / a descartar con motivo

@dataclass(frozen=True, slots=True)
class WakeCheck:
    orch_id: str
    fact_key: str
    sent_at: datetime            # `orch_last_at` de v1 se escribe y nunca se lee: se deja de guardar

class Attention:                             # antes last_alert_check + unanswered_streak + cli silence rm
    def observe(self, foto: Foto, projects: frozenset[str]) -> tuple[WakeEvent, ...]: ...
    def note_sent(self, pid: str, check: WakeCheck, *, counts: bool) -> None: ...
    def escalation_due(self, pid: str, *, max_unanswered: int) -> bool: ...
    def reset(self, pid: str) -> None: ...   # entrada en cuota y silence rm, por la misma puerta

@dataclass(frozen=True, slots=True)
class CutMemo:
    project_id: str
    session_id: str | None
    summary: str
    cut_at: datetime

@dataclass(frozen=True, slots=True)
class Baseline:
    """Lo que ya se le dijo al coordinador: el punto de comparación de F9, F2b y F7."""
    sessions: frozenset[tuple[str, str]] | None    # (project_id, session_id); None = nunca observado
    pr_ci: Mapping[tuple[str, int], CiState]        # último CI reconocido por PR abierto
    cuts: Mapping[str, CutMemo]                     # F7 vistos y no entregados
    @classmethod
    def from_foto(cls, foto: Foto | None) -> Baseline: ...    # migración y `timbre detect --prev-foto`
    def known_session_ids(self) -> frozenset[str] | None: ...
    def remember_cuts(self, hechos: Sequence[Hecho]) -> tuple[Baseline, tuple[Event, ...]]: ...
    def advance(self, foto: Foto, *, processed: frozenset[str], pr_frozen: frozenset[str],
                kept_ci: frozenset[tuple[str, int]], delivered: Callable[[str], bool],
                cut_fresh_seconds: int, now: datetime) -> tuple[Baseline, tuple[Event, ...]]: ...

@dataclass(frozen=True, slots=True)
class F1Anchor:                              # antes sent_keys[f9].f1_baseline
    project_id: str
    idle_at: datetime
    orch_last_at: datetime
    orch_id: str
    sent_at: datetime
    wake_turn_id: str | None

def resolve_anchors(anchors: Mapping[str, F1Anchor], foto: Foto, marks: Marks
                    ) -> tuple[dict[str, datetime], dict[str, F1Anchor]]: ...   # pura: no muta

@dataclass
class Ledger:
    marks: Marks
    alerts: AlertQueue
    attention: Attention
    quota: QuotaBook
    baseline: Baseline
    f1_anchors: dict[str, F1Anchor]
    unreadable_since: dict[str, datetime]     # proyecto -> primer tick con hueco PROJECT (aviso ≥ 10 min, §3.4)
    @classmethod
    def load(cls, state_dir: Path) -> Ledger: ...        # v1 (+ last_foto.json) -> v2; StateCorruptionError
    def to_dict(self) -> dict[str, Any]: ...             # v2
    def export_v1(self) -> tuple[dict[str, Any], dict[str, Any] | None]: ...   # para revertir limpio
```

```python
# quota.py (la máquina de estados sale de dispatch y de state)
@dataclass
class QuotaBook:
    waits: dict[str, QuotaWait]                  # sin tz_label, error_excerpt, david_notified_at
    answered: dict[str, frozenset[str]]          # antes ignored_failed_turns

@dataclass(frozen=True, slots=True)
class EntryNotice:
    project_id: str
    fact_key: str                                # keys.quota_enter(...)
    text: str

@dataclass(frozen=True, slots=True)
class QuotaStep:
    book: QuotaBook
    blocked: frozenset[str]
    probes: tuple[Hecho, ...]                    # Q_quota_back
    notices: tuple[EntryNotice, ...]             # un Telegram por espera nueva o subida a saldo
    events: tuple[Event, ...]

ProviderLookup = Callable[[str, str], str | None]

def step(book: QuotaBook, foto: Foto, *, projects: frozenset[str], now: datetime,
         machine: str, default_provider: ProviderLookup) -> QuotaStep: ...
def after_probes(book: QuotaBook, *, delivered: Callable[[str], bool],
                 projects: frozenset[str], now: datetime) -> tuple[QuotaBook, tuple[Event, ...]]: ...
```

```python
# detector.py
@dataclass(frozen=True, slots=True)
class Detection:
    hechos: tuple[Hecho, ...]                 # frescos ordenados (proyecto, clase, clave) + cortes recordados al final
    held_ci: frozenset[tuple[str, int]]       # F2b que esperan a que su trabajador se asiente

def detect(foto: Foto, *, baseline: Baseline, projects: frozenset[str] | None = None,
           f1_anchors: Mapping[str, datetime] | None = None,
           config: DetectorConfig = DetectorConfig()) -> Detection: ...

@dataclass(frozen=True, slots=True)
class _Project:                               # se calcula una vez por proyecto
    id: str
    orch: SessionSnapshot
    sessions: tuple[SessionSnapshot, ...]
    owned_prs: frozenset[int]
    open_prs: Mapping[int, PrSnapshot]

_RULES = (_f4, _f6_f7, _f1, _f8, _f9, _reviews, _f2b, _f5)   # el orden importa: F6/F7 marcan antes de F1
def _fact(kind: FactKind, p: _Project, key: str, summary: str, **extra: Any) -> Hecho: ...   # única fábrica
```

```python
# decide.py
@dataclass(frozen=True, slots=True)
class View:
    """La parte de la Foto sobre la que este tick puede actuar."""
    foto: Foto
    processed: frozenset[str]      # dentro de --only-project y leídos enteros
    pr_frozen: frozenset[str]      # sin datos de PR (gh) o en espera de cuota
    @classmethod
    def of(cls, foto: Foto, only_projects: frozenset[str] | None) -> View: ...

class HoldReason(str, Enum):        # el valor es el nombre del evento de hoy
    QUOTA = "suppressed_quota_wait"
    NONSTANDARD = "deferred_nonstandard_activity"
    SILENCED = "suppressed_silenced"
    F8_COVERED = "f8_covered_by_notice"

@dataclass(frozen=True, slots=True)
class PlannedNotice:
    notice: Notice
    recovery_cid: str | None
    keys: tuple[str, ...]            # hechos + F8 que cubre
    spoken_for: tuple[str, ...]      # F1 que el corte cubre al confirmarse
    anchors: Mapping[str, F1Anchor]  # F9 de trabajadores inactivos

@dataclass(frozen=True, slots=True)
class Plan:
    view: View
    quota: QuotaStep
    wake: tuple[WakeEvent, ...]
    nonstandard: tuple[DavidAlert, ...]
    drift: tuple[DavidAlert, ...]
    notices: tuple[PlannedNotice | DavidAlert, ...]    # en el mismo orden de envío que hoy
    held: tuple[Held, ...]
    held_ci: frozenset[tuple[str, int]]                # F2b retenidos por el detector
    ci_holds: tuple[tuple[tuple[str, int], HoldReason | Deferral], ...]   # F2b retenidos por una compuerta, con motivo
    baseline: Baseline                                 # ya con los cortes de este tick recordados
    anchors: dict[str, F1Anchor]

def decide(foto: Foto, ledger: Ledger, silence: SilenceStore, config: TickConfig,
           *, default_provider: ProviderLookup) -> Plan: ...
```

```python
# delivery.py
class Outlet(Protocol):
    def send(self, argv: list[str], meta: Meta) -> SendOutcome: ...    # DRY | OK | FAILED(rc, detail, cid_not_found)
    def notify(self, text: str, meta: Meta) -> NotifyOutcome: ...      # DRY | OK | FAILED(detail)
    def checkpoint(self) -> None: ...                                  # guarda el ledger antes y después de cada acción externa
    def silence(self, pid: str, reason: str, at: datetime) -> None: ...

class RealOutlet: ...    # ejecuta; checkpoint escribe state.json con store.atomic_write_json
class DryOutlet: ...     # registra dry_run_<x> con meta y devuelve DRY; checkpoint no hace nada

def execute(plan: Plan, ledger: Ledger, outlet: Outlet, tel: Telemetry,
            config: TickConfig) -> Outcome: ...

@dataclass(frozen=True, slots=True)
class Outcome:
    kept_ci: frozenset[tuple[str, int]]   # F2b diferidos: su evidencia se conserva
    sent_count: int
```

```python
# tick.py
@dataclass(frozen=True, slots=True)
class TickConfig:
    detector: DetectorConfig = DetectorConfig()    # 120/600/900 viven solo aquí
    max_unanswered_alerts: int = 2
    only_projects: frozenset[str] | None = None
    dry_run: bool = False

def run_tick(*, state_dir: Path, machine: str | None = None, runner: CommandRunner | None = None,
             notifier: Notifier | None = None, ao_bin: str | None = None, gh_bin: str | None = None,
             config: TickConfig = TickConfig(), now: Callable[[], datetime] | None = None) -> TickReport:
    env = TickEnv.build(state_dir, machine, runner, notifier, ao_bin, gh_bin, config, now)
    with env.lock() as held:                                   # nulo en dry-run
        if not held:
            return env.report("busy")
        ledger = env.load_ledger()                             # StateError -> alerta 1 vez por huella
        if ledger is None:
            return env.report("state_error")
        outlet = env.outlet(ledger)                            # Real o Dry: la única bifurcación
        delivery.retry_alerts(ledger, outlet, AlertPhase.EARLY, env.retry_context())
        read = read_foto(**env.read_args())
        if not isinstance(read, FotoOk):
            delivery.report_stop(read, ledger, outlet, env)    # offline silencioso; contrato: 1 alerta por plantilla
            return env.report_stop(read)
        plan = decide(read.foto, ledger, env.silence, config, default_provider=env.ao.default_provider)
        outcome = delivery.execute(plan, ledger, outlet, env.tel, config)
        ledger.quota, events = quota.after_probes(ledger.quota, delivered=ledger.marks.delivered,
                                                  projects=plan.view.processed, now=read.foto.captured_at)
        ledger.baseline, more = plan.baseline.advance(read.foto, processed=plan.view.processed,
                                                      pr_frozen=plan.view.pr_frozen | plan.quota.blocked,
                                                      kept_ci=plan.held_ci | ci_kept_by(KINDS, plan.ci_holds, outcome.deferrals),   # derivado de la tabla KINDS (notas 9 y 3)
                                                      delivered=ledger.marks.delivered, ...)
        env.tel.emit_all(events + more)
        outlet.checkpoint()
        return env.report("ok", plan, outcome)
```

### 3.3 Cómo corre un tick nuevo (orden de acciones externas idéntico al de hoy)

1. Candado (`OsLock`; nulo en dry-run). 2. `Ledger.load` (migra v1 si hace falta). 3. Reintentos `EARLY`.
4. `read_foto`. Si AO está caído o un comando **global** rompe contrato: termina como hoy (sin Telegram si está
caído; un Telegram por plantilla y versión si es contrato). 5. `decide()` sin efectos: `View` (proyectos
procesados = `--only-project` ∩ leídos enteros), alertas de huecos con contrato roto, alertas de actividad no
estándar, `quota.step`, `attention.observe`, anclas F1, `detect`, cortes recordados, filtros con motivo en el
mismo orden de hoy (cuota → +sondeos Q → coordinador no estándar → silencio / ya entregado → cobertura F8),
planificación de avisos. 6. `execute()` en este orden: alertas no estándar → reintentos `AFTER_FOTO` → avisos de
entrada en cuota → reintentos `AFTER_QUOTA` → avisos (ao send / Telegram / escalada) en el orden del plan.
7. `after_probes`, `Baseline.advance`, `checkpoint` final.

Las dependencias dentro del tick que hoy existen se conservan en `execute()` y solo ahí: la racha sube una vez
por proyecto y tick (`counts = kind_label != "Q_quota_back"` escrito **una** vez), la escalada se evalúa por
aviso contra la racha viva, y un recover-only que se rinde cae al envío nuevo en la misma iteración.

En dry-run la única diferencia está en el `Outlet`. Consecuencia buscada: el ensayo usa la racha ya reseteada por
un despertar confirmado en ese mismo tick; hoy el ensayo no aplica esa confirmación y puede mostrar una escalada
que el tick real no haría. Es solo salida de diagnóstico; no cambia ningún envío. Lo declaro igual (§5).

### 3.4 Aislamiento de lecturas (B1) con una sola regla

| Lo que falla | Hoy | Nuevo |
| --- | --- | --- |
| `ao status`, `ao project ls`, sobre de `ao session ls` | Offline o contrato: tick entero | Igual (son globales) |
| Valor desconocido en una sesión: rol (`reviewer`), `activity` ausente o no texto | Contrato: tick entero | Rol desconocido: la sesión se ignora; `activity` rara: `unknown` (invariante de AGENTS). Una alerta de deriva por versión y plantilla |
| Campo obligatorio inválido en un ítem de `session ls` con proyecto legible | Contrato: tick entero | Hueco `PROJECT` de ese proyecto + alerta de deriva (deduplicada) |
| Ítem sin `projectId` legible | Contrato: tick entero | Se ignora; su id, si se lee, sigue "conocido" en la línea base; alerta de deriva |
| `ao project get X`, `ao session get S`, `ao review ls S` con TRANSIENT/MISSING/REJECTED | Offline (124) o contrato: tick entero | Hueco `PROJECT`; sin Telegram. El tercer TRANSIENT por ítem del mismo tick pasa a `DaemonOffline` (`TRANSIENT_ITEM_LIMIT`) |
| Lo mismo con CONTRACT | Contrato: tick entero | Hueco `PROJECT` + alerta de deriva deduplicada |
| Cualquier comando con OFFLINE | Offline: tick entero | Igual |
| `gh pr list` de un repo | `gh_errors`, PR congelados | Hueco `PRS`, PR congelados (igual) |
| `ao.db` | `reports_error`, F8 ciego | Hueco `REPORTS` (igual) |

Un proyecto con hueco `PROJECT` se trata **exactamente** como un proyecto fuera de `--only-project`: sin hechos,
sin cambios en su cuota, sin confirmar despertares, sus alertas de cola esperan, su línea base no avanza. Así B1
no necesita mecanismo propio: usa el que ya sostiene `--only-project`, y los 19 chequeos de `only_projects`
pasan a ser uno (`View.processed`). La línea base nunca olvida un id que no pudo leer, así una sesión que vuelve a
leerse no dispara un F9 falso.

**Que el aislamiento no se vuelva un punto ciego (injerto del candidato 1).** Hoy un fallo de una sesión es ruidoso
(tumba el tick y avisa). Al aislarlo, un proyecto podría quedarse sin revisar en silencio durante horas. El
`Ledger` guarda `unreadable_since[pid]` (se fija en el primer tick con hueco `PROJECT`, se borra en el primer
tick leído entero). Si un proyecto sigue con hueco ≥ 10 min, **sea cual sea el motivo** (TRANSIENT, MISSING,
REJECTED o CONTRACT), suena **un** Telegram por episodio con clave
`keys.unreadable(machine, pid, since)` = `unreadable:{machine}:{pid}:{since}`: "Timbre no puede revisar el
proyecto X desde HH:MM; los demás siguen". El umbral de 10 min lo aprobó David (§11). En disco es una clave nueva
que el código v1 ignora.

Por qué también los de contrato (P1-1 de la ronda 1 de Fable): la alerta de deriva se deduplica por máquina,
versión y plantilla durante 7 días, sin proyecto. Si un proyecto ya hizo sonar la deriva el lunes y otro proyecto
cae en la misma deriva el miércoles, la deriva ya no suena; sin este aviso, el segundo proyecto quedaría sin revisar
y David sin ningún Telegram hasta que caduque la marca. Hoy ese segundo fallo sí avisa (la clave lleva el id de
sesión). La deriva dice "AO cambió"; este aviso dice "este proyecto lleva N minutos sin revisarse": son dos hechos y
cada uno suena una vez por episodio. Costo: un Telegram más por episodio de contrato que dure más de 10 min.

### 3.5 La regla única de avance de la línea base

```text
advance(baseline, foto, processed, pr_frozen, kept_ci, delivered):
  sesiones:  para TODOS los proyectos -> todos los ids que listó `session ls` (global y leído entero), incluidas
               las sesiones cuyo `session get` o `review ls` falló: siguen en `Foto.sessions` con su hueco marcado
               (nota 2 de la ronda 2),
               menos trabajadores vivos nuevos cuyo F9 no está entregado (de cualquier proyecto);
             más los ids que ya tenía y que este tick llegaron como ítems ilegibles;
             si la línea base era None (primer tick), se adoptan todos los ids leídos.
             (Así reproduce exactamente `_merge_last_foto` + `_unannounced_workers`, `dispatch.py:1128-1132` y
             `1333-1354`: hoy las sesiones de un proyecto no procesado también se refrescan; nota 2 de la ronda 1.)
  PR:        para proyectos en pr_frozen o no procesados -> lo que ya tenía;
             para los demás -> CI actual, salvo kept_ci, que conserva el CI anterior (pending).
  cortes:    los recordados sin entregar y con <= cut_fresh s; caducados -> evento cut_expired.
```

`kept_ci` = retenidos por el detector ∪ diferidos en la entrega.

**Una sola tabla por tipo de hecho (injerto del candidato 2).** Hoy la política de cada tipo está repartida: la
regla de racha `kind_label != "Q_quota_back"` en 3 sitios, qué tipos se agrupan en `_CI_NOTICE_KINDS`, qué tipos
cubren un F8 en una tupla dentro de `run_tick`, qué sobrevive al silencio en el orden de los bucles. Todo pasa a un
registro con una fila por `FactKind`, que leen `detector`, `decide`, `delivery` y `Baseline.advance`. Un tipo nuevo
es una fila nueva; no hay otro sitio donde decidirlo.

```python
# models.py
@dataclass(frozen=True, slots=True)
class KindSpec:
    kind: FactKind
    targets: frozenset[FactTarget]    # F5_stalled_2h sale a los dos destinos (`detector.py:649-674`; nota 10)
    edge: Literal["level", "baseline_sessions", "baseline_ci", "baseline_cut"]   # qué memoria de borde usa
    keeps_edge_on: frozenset[HoldReason | Deferral]     # motivos que conservan la evidencia del borde
    counts_toward_streak: bool                          # False solo para Q_quota_back
    covers_reports: bool                                # F1, F6, F7 absorben el F8 de la misma sesión
    groups_with: frozenset[FactKind] = frozenset()      # F1 + F2_ci_done en un aviso

KINDS: Mapping[FactKind, KindSpec] = { ... }            # 12 filas; una prueba fija cada fila con c46fabe

_EDGE_KEPT_ALWAYS = frozenset({HoldReason.QUOTA, HoldReason.NONSTANDARD, HoldReason.SILENCED,
                               Deferral.ORCH_BUSY, Deferral.SEND_ERROR, Deferral.RECOVER_TRANSIENT,
                               Deferral.NO_LIVE_ORCH, Deferral.ESCALATED})
# Medido en c46fabe:
#   F9 (baseline_sessions) y F7 (baseline_cut): keeps_edge_on = _EDGE_KEPT_ALWAYS (sobreviven a todo salvo entrega;
#     F7 además caduca a los 900 s).
#   F2_ci_done (baseline_ci): keeps_edge_on = {QUOTA, NONSTANDARD, ORCH_BUSY, SEND_ERROR, RECOVER_TRANSIENT}:
#     SILENCED y la escalada consumen el borde de F2b. La diferencia es del código actual y se conserva tal cual;
#     David aprobó unificarla: PR-F2b (§11) cambia esta fila.
#   Tipos "level" (F1, F2a, F3, F4, F5, F6, F8, Q): se re-derivan de la foto en cada tick; solo dejan marca al entregarse.
```

Esto reemplaza a `CI_EVIDENCE_KEPT`, a `_CI_NOTICE_KINDS`, a la tupla de tipos que cubren F8 y a las tres copias de
la regla de racha.

### 3.6 Invariantes de AGENTS.md: dónde quedan

| Invariante | Dónde se cumple | Qué lo hace fallar |
| --- | --- | --- |
| Única acción externa: `ao send --steer` a coordinador vivo del mismo proyecto + Telegram fijo | `guard.ActionGuard` + allowlist; todo envío pasa por `delivery.RealOutlet` | `tests/test_guard.py` (se conserva) + lint AST nuevo: `scope="send"` solo aparece en `ao.py` (`AoClient.send`), y `AoClient.send` solo lo llaman `delivery.py` y `rules.py` |
| El tick no muere por un valor nuevo | `ao.classify`, `View`, huecos por proyecto | `tests/test_tick_isolation.py` (§7, PR2) por `read_foto` y `run_tick` |
| Un hecho, una clave por episodio | `keys.py` | prueba con literales por clase + red de reproducción (cid igual) |
| AO por su CLI; `ao.db` solo `mode=ro` | `lector._read_pending_reports` (sin cambio) | `tests/test_lector.py::TestThePendingReportsRead` (se conserva) |
| Escrituras con `atomic_write_json` | `store.py`; `lector._save_repo_cache` pasa a usarla | lint AST: `os.replace`/`open(..., "w")` solo en `store.py` |
| `quota_wait` guarda toda parada; `kind` decide promesa y cadencia | `quota.py` (`step`, `entry_text`, `probe_interval`) | `tests/test_quota.py` + `TestQuotaIncidentTransitions` (se conservan) |
| Producción corre desde un clon de `main` | procedimiento §8 | `commit=` en el registro del tick |
| `guard.py` es el único que invoca `subprocess` | igual | `tests/test_guard.py` (lint existente, línea 580) |

---

## 4. Modelo de estado persistente y migración

### 4.1 Archivos

| Archivo | Hoy | Nuevo |
| --- | --- | --- |
| `state.json` | v1, sin tipo | v1 tipado (PR4, misma forma JSON) → v2 (PR5) |
| `last_foto.json` | foto fusionada, entrada del detector | se lee para migrar; se mueve a `respaldos/last_foto.v1.<ts>.json` **solo después** de que `state.json` v2 quede escrito en disco (orden fijo, §4.3); solo `export-v1` vuelve a escribirla (§4.4) |
| `silence.json` | sin cambio | sin cambio |
| `repo_cache.json` | escritura propia | misma forma, escrita con `atomic_write_json` (claves ordenadas como hoy) |
| `events.jsonl` | 47 dicts a mano | mismos nombres y campos vía `Telemetry.emit(event, **campos)` |
| `timbre.lock` | archivo PID con O_EXCL | `timbre.tick.lock` con flock/msvcrt (PR9) |
| `respaldos/state.v1.<ts>.json` | — | copia previa a la primera escritura v2, una sola vez |

### 4.2 `state.json` v2 (forma)

```json
{
  "version": 2,
  "sent_keys": {"<fact_key>": {"status": "sent", "updated_at": "...", "target": "david", "kind": "...",
                 "client_message_id": "...", "orch_id": "...", "covered": [], "spoken_for": [],
                 "recover_failures": 0, "sticky": false}},
  "pending_david_alerts": [{"fact_key": "...", "text": "...", "queued_at": "...", "kind": "...", "project_id": "..."}],
  "last_alert_check": {"<pid>": {"orch_id": "...", "fact_key": "...", "sent_at": "..."}},
  "unanswered_streak": {"<pid>": 0},
  "quota_wait": {"<pid>": {"since": "...", "source_session_id": "...", "source_turn_id": "...", "resume_at": null,
                 "next_check": "...", "seen_turn_ids": [], "probe_seq": 0, "resume_source": null,
                 "notice_pending": false, "kind": "unknown", "provider": null, "default_provider": null}},
  "ignored_failed_turns": {"<pid>": ["<turn_id>"]},
  "baseline": {"sessions": [["<pid>", "<sid>"]], "pr_ci": [["<pid>", 12, "pending"]],
               "cuts": {"<f7 key>": {"project_id": "...", "session_id": "...", "summary": "...", "cut_at": "..."}}},
  "f1_anchors": {"<sid>": {"project_id": "...", "idle_at": "...", "orch_last_at": "...", "orch_id": "...",
                 "sent_at": "...", "wake_turn_id": null}},
  "unreadable_since": {"<pid>": "..."},
  "notified_nonstandard": {"<key>": "..."}
}
```

Los nombres v1 de las piezas cuya forma no cambia se conservan a propósito: el código viejo los lee igual y una
reversión de emergencia sin exportar no reenvía nada de lo que dependa de `sent_keys` (§4.4). Los campos opcionales
vacíos no se escriben (`covered`, `spoken_for`, `recover_failures`, `sticky` solo si tienen valor), para que un
`sent_keys` v2 sea byte a byte el v1 cuando no hay nada en vuelo.

### 4.3 Migración v1 → v2, campo por campo

Función pura `migrate_v1(state: Mapping, last_foto: Mapping | None) -> Ledger`. Las anclas F1 salen de la clave
`f9:{pid}:{sid}` con `keys`; el proyecto de una sesión de `covered_idle` sale de `last_foto.json`.

| Campo v1 | Destino v2 | Regla |
| --- | --- | --- |
| `version: 1` | `version: 2` | — |
| `sent_keys[k]` `status`, `updated_at`, `client_message_id`, `orch_id`, `target`, `kind`, `covered`, `recover_failures` | `sent_keys[k]` (`Mark`) mismos nombres | 1:1; carga **tolerante como hoy**: `from_dict` actual conserva toda entrada que sea objeto y `cleanup` no poda una sin fecha (`state.py:498-502`, `604-606`), así que una marca sin `status` o sin `updated_at` se conserva (sin fecha no se poda), no se descarta: descartar una marca `sent` sería reenviar (nota 4); campos desconocidos como `nota` (visto en Gon-PC) se conservan tal cual; prefijos desconocidos (`rate_cap`, `escalate_cap`) se conservan y caducan a los 7 días como hoy |
| `sent_keys[k].covered_idle` `{sid: spell}` (solo en `pending_send`) | `sent_keys[k].spoken_for` `[keys.f1(pid, sid, spell)]` | `pid` = proyecto de `sid` en `last_foto`; si `sid` no está, se descarta (sin sesión no hay F1 que cubrir) |
| `sent_keys[f9(pid,sid)].f1_baseline` `{idle_at, orch_last_at, wake_turn_id?}` | `f1_anchors[sid]` | se recorren **las entradas de `sent_keys` que traen `f1_baseline`** (no las sesiones de `last_foto`: un F9 en `pending_send` tiene ancla y su trabajador no está en la foto, nota 6); `pid` y `sid` salen de la clave `f9:{pid}:{sid}` con `keys`; `orch_id` y `sent_at` = `orch_id` y `updated_at` de esa entrada. Entre `begin` y la recuperación el ancla viaja en el `Mark` en vuelo; `sent_at` pasa a ser la hora de la recuperación, como hoy (`dispatch.py:2183-2191`) |
| `hourly_sends` | — | se borra (tope muerto) |
| `last_alert_check`, `unanswered_streak` | mismos nombres (`Attention`) | 1:1, menos `last_alert_check[pid].orch_last_at`, que nadie lee (comprobado con `grep`: solo se escribe en `dispatch.py:2198` y `:2362`); el código v1 lee `sent_at`, `orch_id` y `fact_key` con `.get` |
| `pending_david_alerts` | mismo nombre (`AlertQueue`) | 1:1; ítems sin `fact_key` o `text` se descartan como hoy |
| `quota_wait[pid]` | mismo nombre | 1:1 menos `tz_label` (se deriva: `UTC+8` si hay `resume_at`, si no `sin hora`), `error_excerpt` y `david_notified_at` (nunca se leen para decidir); `kind` ausente se infiere como hoy (`_stop_kind`) |
| `ignored_failed_turns` | mismo nombre (`QuotaBook.answered`) | 1:1 |
| `notified_nonstandard[k] = ts` | `sent_keys[k].sticky = true` **y** el mapa `notified_nonstandard` se sigue escribiendo hasta el PR11 de limpieza (§4.4, §7) | si `sent_keys[k]` existe se marca sticky; si no, se crea `Mark(status="sent", updated_at=ts, target="david", sticky=True)`. La marca sticky se fija también al entregar desde la cola: `QueuedAlert` lleva `sticky` (nota 21) |
| `pending_cuts[k]` | `baseline.cuts[k]` | `cut_at` = `cut_at` o, si falta, `detected_at` (regla actual); sin `project_id` o `summary` se descarta como hoy |
| `covered_idle[sid] = spell` | `sent_keys[keys.f1(pid, sid, spell)] = Mark(status="sent", updated_at=spell, target="orchestrator")` | `pid` de `last_foto`; sesión ausente → se descarta |
| `last_foto.json` `sessions` | `baseline.sessions` | pares `(project_id, id)`; foto ausente o ilegible → `None` (igual que hoy con `prev_foto=None`: ningún F9 ese tick). Con `sessions = None`, el primer `advance` adopta **todos** los ids leídos, también los de proyectos con hueco, como hoy una primera foto los da por conocidos (`dispatch.py:1071-1072`; nota 7) |
| `last_foto.json` `open_prs` | `baseline.pr_ci` | `(project_id, number) → ci_state` (el detector solo lee eso) |
| resto de `last_foto.json` | — | no se usa |

**Orden fijo de la migración** (P1-3 de la ronda 2 de Fable). Con `last_foto.json` saliendo del camino, la migración
deja de poder repetirse si ese movimiento ocurre antes de tiempo: si el primer tick con código nuevo no llega a
guardar (un `autostart install` que hace `bootout` a mitad de tick, un `ao status` de más de 10 s que termina en
`daemon_offline`, un primer guardado que falla), el siguiente encontraría v1 sin foto y migraría en frío. Por eso:

1. **Cargar no toca disco.** `Ledger.load` migra en memoria. Una carga que no termina en guardado no escribe ni mueve
   nada: `tick --dry-run`, `detect --state-dir`, y un tick que termina `busy`, `daemon_offline`,
   `cli_contract_error` o `state_error`. La siguiente carga vuelve a migrar desde los mismos archivos, con el mismo
   resultado. En ese sentido la migración es idempotente.
2. **Primer guardado de un tick real, en este orden:**
   - (a) copiar `state.json` v1 a `respaldos/state.v1.<ts>.json`; si ya existe una copia, no se pisa;
   - (b) escribir `state.json` v2 con `atomic_write_json`;
   - (c) solo entonces mover `last_foto.json` a `respaldos/last_foto.v1.<ts>.json`.
   Un corte entre (a) y (b) deja v1 y la foto intactos. Un corte entre (b) y (c) deja v2 y la foto.
3. **Una carga v2 que todavía encuentra `last_foto.json`** (corte entre b y c) la mueve **sin leerla**.
4. **Sin `state.json` pero con `last_foto.json`**, la línea base se construye desde la foto, como hoy
   (`dispatch.py:1598`). Sin ninguno de los dos: ledger vacío y `Baseline.sessions = None`, igual que hoy.
5. **Si el código nuevo migra un v1 y ya existe `respaldos/state.v1.*`**, es señal de que algo devolvió el estado a
   v1 (un clon viejo, una reversión). Queda el evento `remigrated_v1` y suena un Telegram por huella del archivo
   (nota 5 de la ronda 2).

Prueba: `test_ledger.py::test_a_first_tick_that_does_not_save_loses_no_pending_edge` (`run_tick`: estado v1 con un
F9 y un F2b pendientes; el tick 1 termina `daemon_offline`; el tick 2 está sano; cada aviso suena una vez y la foto
queda en `respaldos/` después del tick 2, no antes). En la red, `--cut-migration` gana una variante cuyo primer tick
de la cabeza no escribe.

### 4.4 Reversión

**Corrección de la ronda 1 (P1-2 de Fable).** La versión anterior de esta sección decía "exportar y luego
checkout del commit viejo". Así no funciona: entre la exportación y el cambio de código, el tick programado (cada
60 s, todavía con el código nuevo) vuelve a cargar el v1, lo migra y deja v2 otra vez. El código viejo termina
leyendo v2, que es el caso de emergencia, y repite un Telegram ya entregado (comprobado con `c46fabe`: 1 Telegram
antes, 2 después, mismo texto). La reversión queda así:

**Runbook de reversión de la ola 2** (por máquina; se ensaya en el canario antes de desplegar):
1. Detener la tarea: `python -m timbre autostart uninstall --json` desde la carpeta de producción. Comprobar que no
   corre ningún tick (`pgrep -f "timbre tick"` en macOS; `Get-Process pythonw` en Gon-PC).
2. `python -m timbre state export-v1 --state-dir <dir>` con el código nuevo. `export-v1` **toma el candado del
   tick y se niega (código 1, `busy`) si está ocupado**, igual que `silence add/rm`. Escribe `state.json` v1 y una
   `last_foto.json` con las sesiones y PR de la línea base, en el formato que el código viejo espera.
3. Cambiar el código. **Destino fijo**: la reversión de la ola 2 deshace los merges de PR6 y PR5 y aterriza en el
   merge del PR4. Si además hubiera que deshacer el PR4, aterriza en el último merge de la ola 1. Nunca en un commit
   intermedio sin nombre.
4. Reinstalar la tarea (`autostart install`, AGENTS.md paso 3) y comprobar el siguiente tick (`commit=`,
   `status=ok`).

**Qué lee el disco tras revertir** (P1-2, segundo hueco). Tras revertir el PR5 no lee `c46fabe` sino el cargador
tipado del PR4. Regla: **el cargador del PR4 acepta `version` 1 y 2**. Con 2 lee solo las piezas con nombre v1
(que v2 conserva a propósito, §4.2) más `notified_nonstandard` (ver abajo), ignora las demás y emite el evento
`state_version_ahead`. Una `version` mayor que 2 da `state_error`. El cargador final (§6.7) rechaza versiones
desconocidas, pero 1 y 2 son conocidas para todo el código desde el PR4.

**v2 sigue escribiendo `notified_nonstandard`** (además de las marcas sticky) hasta el PR11 de limpieza (§7). Es barato y
hace que ni la reversión de emergencia repita un aviso ya entregado.

**v2 sigue escribiendo `covered_idle`** (además de `spoken_for`) hasta el PR11, por la misma razón: el cargador del
PR4 decide la cobertura con `covered_idle` y descarta `spoken_for`. Se escriben dos piezas derivadas: el mapa de la
raíz con las coberturas que v2 ya cuenta como entregadas, y —en una marca `pending_send` con `spoken_for`— los spells
que esa marca cubre. Sin ellas, una reversión de emergencia sin `export-v1` recuperaba o reenviaba un F1 que un F7 ya
había cubierto y perdía la cobertura de un F7 en vuelo al confirmarlo (hallazgo P1 de la auditoría del 2026-11-29).
El cargador v2 no lee esos campos: los deriva en cada escritura desde `spoken_for` y las marcas
(`tests/test_ledger.py::TestTheEmergencyRollbackToPr4`).

**Orden de `export-v1`**: primero `last_foto.json`, después `state.json` v1. Un corte entre ambos deja el v2 intacto
con su `baseline` y el reintento exporta limpio; al revés quedaba un v1 sin `baseline` y sin foto, y el reintento
perdía `sessions` y `pr_ci` para siempre (hallazgo P1 de la auditoría del 2026-11-29,
`tests/test_ledger.py::TestExportV1Cli::test_a_failed_export_keeps_the_v2_state_and_a_retry_restores_both_files`).

**`last_foto.json` sale del camino al migrar** (nota 5 de la ronda 1), una vez que el v2 ya está escrito (orden
fijo de §4.3). Se mueve a `respaldos/last_foto.v1.<ts>.json`. Así un clon con código viejo que toque el `state_dir`, o una reversión de
emergencia, arranca en frío (sin F9 ni F2b ese tick, sin duplicados) en lugar de leer una foto congelada que, pasados
los 7 días de las marcas, volvería a anunciar F9 ya entregados (nota 1 de la ronda 1). `export-v1` es el único que
vuelve a escribir una `last_foto.json`.

**Reversión de emergencia** (checkout sin exportar, por ejemplo si el código nuevo no arranca): el código viejo
ignora `version` y lee `sent_keys`, `pending_david_alerts`, `quota_wait`, `ignored_failed_turns`,
`last_alert_check`, `unanswered_streak` y `notified_nonstandard`, con los mismos nombres y la misma forma. Por eso no
reenvía nada entregado de esas piezas. Sin `last_foto.json` arranca en frío. Lo que se pierde, dicho con nombre (nota 5 de la ronda 2): los memos F7 en
vuelo (≤ 15 min), las anclas F1 (puede faltar un F1; no duplica), los F9 de trabajadores aún sin anunciar y los
bordes F2b en vuelo; con el PR-F2b, también los F2b guardados bajo silencio. Nada entregado se repite. Esto queda
en el runbook del PR5.

**Garantías y pruebas:**
- Ida y vuelta `export_v1(migrate_v1(s, f)) == normalizar(s, f)` sobre generados aleatorios y sobre las copias
  redactadas de las 3 máquinas.
- En `tools/replay_diff.py --reverse` hay tres variantes:
  - (a) exportar y arrancar la base;
  - (b) **exportar → 1 tick de la cabeza → base**: reproduce el error del runbook viejo. Con el runbook nuevo
    nunca pasa, porque la tarea está detenida, pero la variante demuestra que el resultado se limita a la lista de
    emergencia de arriba;
  - (c) la misma reversión contra la cabeza del PR4 en lugar de `c46fabe`.
- `test_ledger.py::test_export_v1_refuses_while_a_tick_holds_the_lock` (`main(["state","export-v1",...])`).
- `test_ledger.py::test_the_pr4_loader_reads_a_v2_state_without_resending` (`run_tick` sobre un `state.json` v2).

---

## 5. Cómo queda cada problema y cada bug

| # | Problema | Resolución | Lo que se borra |
| --- | --- | --- | --- |
| 1 | Memoria de entrega repartida; foto adulterada; `_f1_baselines` muta | `Baseline` (F9, F2b, F7) con una regla de avance; `Marks` tipado; `spoken_for` en vez de `covered_idle`; anclas F1 aparte y resueltas por función pura; el detector recibe la foto real | `_merge_last_foto`, `_unannounced_workers`, `_remember_cuts`, `_is_covered_idle`, `_idle_spell_for`, `covered_idle`, `pending_cuts`, `notified_nonstandard`, `deferred_ci_prs` en 6 sitios, `detect_with_held`, `load_last_foto`/`save_last_foto` del camino de decisión |
| 2 | `run_tick` 933 líneas, 19 dry-run, 19 `only_projects`, 5 bucles `kept`, contabilidad duplicada, racha ×3, reintentos ×3, 46 dicts, 9 `save` | `decide()` + `execute()`; dry-run en el `Outlet`; `View.processed`; filtros con `HoldReason` y un evento común; `confirm()` único para envío y recuperación; `counts` una vez; `AlertQueue.due(phase)`; `Telemetry.emit`; `checkpoint()` en un sitio (antes y después de cada acción externa: misma protección ante caídas que hoy) | `run_tick` pasa a ≤ 120 líneas (estimado); `_retry_pending_david_alerts`, `_send_or_queue_david`, `_has_pending_alert` se funden en `AlertQueue` + `delivery` |
| 3 | 25 bloques ejecutar/clasificar/JSON; duplicados en `rules.py` ya divergentes | `AoClient.read` + `classify` (una tabla); `rules.py` usa el cliente | `rules._is_daemon_unreachable`, `_format_cmd_error`, `_parse_json`, `_read_ao_version`, `_DAEMON_OFFLINE_PATTERNS`; los 25 bloques de `read_foto` y `_fetch_project_rules` |
| 4 | `_apply_quota_waits` en dispatch | `quota.step` puro + `after_probes`; la lectura de `ao project get` entra como `default_provider` inyectado | `_apply_quota_waits`, `_finalize_quota_backs`, `_notify_quota_entry`, `_quota_timeline` salen de dispatch |
| 5 | `detect_with_held`: 9 reglas, 12 Hechos casi iguales; clave F2 parseada; prefijo recalculado; resúmenes en inglés | una función por regla, `_fact()` única, `keys.py`, `Hecho.pr_number`, `notice.fit_body(kind, pid, head, flexible, tail)` usa `NOTICE_PREFIX`. **Los resúmenes en inglés no se tocan**: cambiar el texto es comportamiento observable; queda para decisión (§11) | `_extract_f2_ci_pr`, prefijos duplicados en `_hung_summary`/`_report_summary` |
| 6 | `PidLock` 143 + `_default_is_pid_alive` 36 con ctypes | `OsLock` sobre flock/msvcrt (ya existe en `state.py:124` como guarda de recuperación; su exclusión entre procesos reales en Windows no está comprobada y se prueba en Gon-PC antes del merge, PR9) | `PidLock`, `_default_is_pid_alive`, `_cleanup_legacy_reclaim_file`, mutex `.guard` |
| 7 | Código muerto | se borra todo lo listado | tope horario (~70 líneas en `run_tick`, `hourly_sends`, limpieza, `_safe_ts_after`, `rate_cap_per_hour`), `_extract_failed_gh_repos` (los huecos dicen qué repos fallaron), `tz_label`/`error_excerpt`/`david_notified_at`, `parse_quota_resume` (sus usos en `test_quota.py` y `test_lector.py` pasan a `classify_provider_stop`), `run_subprocess` (el runner `None` significa el real; también en `autostart.py`), `notified_nonstandard` como fuente de decisión (se sigue escribiendo hasta el PR11 de limpieza, §4.4) |
| 8 | Fronteras | `ActionGuard` a `guard.py`; `[TIMBRE]`/400 y campos de `gh` en `models.py`; `VALID_COMMAND_SCOPES = frozenset(get_args(CommandScope))`; caché con `atomic_write_json`; `silence rm` llama `Attention.reset` por `Ledger`; umbrales solo en `DetectorConfig`; `Ledger.load` lanza `StateCorruptionError` en vez de devolver `None` en silencio | dependencia `rules → dispatch`; 3 copias de prefijo y largo; 2 de campos `gh`; `TickConfig.idle_seconds/stall_seconds/cut_fresh_seconds` |
| 9 | `timbre detect` no reproduce el tick | `timbre detect --state-dir` corre `decide()` sobre el ledger (solo lectura) e imprime el plan con motivos de retención; `--foto/--prev-foto` sigue funcionando con `Baseline.from_foto(prev)` | `_format_detect_human` se simplifica |
| 10 | 3 dobles de AO | `tests/support/ao_world.py`: un solo doble con mapa opcional de respuestas exactas (lo que usa hoy `FakeRunner`), estado de reglas (lo de `FakeProjectRunner`), `ao.db` sqlite temporal | `FakeRunner`, `FakeProjectRunner`, `FakeAoWorld` |
| B1 | Una sesión problemática aborta el tick | §3.4: huecos por proyecto, valores desconocidos degradan, `View.processed` | — |
| B2 | Un Telegram por sesión | `keys.drift(machine, version, template)`; MISSING/TRANSIENT no avisan; texto nuevo para huecos ("Timbre siguió con los demás proyectos"). Las claves de comandos globales quedan iguales a las de hoy | — |
| B3 | Timeout: lector offline, rules contrato | `classify` único: 124 → TRANSIENT en todos; para `rules` un TRANSIENT/OFFLINE es `DaemonOffline` (exit 2) | — |
| B4 | Doble Telegram de escalada | PR-B4, aprobado (§7) | — |
| B5 | Candado con PID reutilizado: `busy` para siempre | `OsLock` (PR9): el SO suelta el candado al morir el proceso; no hay PID que mirar | `PidLock`, `_default_is_pid_alive` |
| B6 | `last_foto.json` ilegible pierde el F9 en silencio | la línea base vive en `state.json` (PR5), que ante daño falla cerrado (`state_error` + aviso por huella) | `load_last_foto` en el camino de decisión |
| B7 | `gh pr list` se trunca a 30 en silencio | PR-B7, aprobado: `--limit 200` en el argv y en la allowlist de `guard`; si la respuesta trae exactamente 200, hueco `PRS` para ese repo (no se concluye que un PR se cerró) | — |

Cambios de comportamiento declarados además de B1-B3 (todos derivados de "una sola clasificación" o de aislar
proyectos; se piden explícitamente en la revisión del plan):

1. `rc 126` (no se pudo ejecutar el binario) en comandos que no son `ao status`: hoy contrato, nuevo OFFLINE.
2. Fallo transitorio de `ao project get X` en la lectura: hoy offline del tick entero, nuevo solo `X` sin procesar.
3. Salida del dry-run: usa la racha reseteada por un despertar confirmado en el mismo tick (§3.3).
4. Evento `f1_covered_by_cut` desaparece (el F1 cubierto queda "ya entregado" y se salta sin evento). Telemetría.
5. `timbre read --json`: `gaps` sustituye a `gh_errors`/`failed_gh_repos`/`reports_error`. Herramienta de diagnóstico.
6. Aviso nuevo de proyecto sin revisar ≥ 10 min (un Telegram por episodio, §3.4). Es la contrapartida de B1.
7. Tres lecturas por ítem TRANSIENT en un tick pasan a `DaemonOffline` (hoy la primera ya lo hacía).
8. B5 y B6 cambian lo que pasa solo en esos escenarios de fallo; B4, B7, F2b bajo silencio y textos en español van en PRs propios, aprobados por David.

---

## 6. Matriz de fallos por frontera

Convención: "entrada" = la función real que ejecuta la prueba. Las pruebas marcadas *nueva* se escriben en el PR
indicado; las demás existen hoy y se conservan.

### 6.1 AO CLI, lecturas globales (`ao status`, `ao project ls`, sobre de `ao session ls`, `ao --version`)

| Punto | Respuesta |
| --- | --- |
| (1) Nivel | Tick. Sin estos datos no hay a qué proyecto atribuir nada; medir más fino sería inventar. La deriva se mide por máquina × versión de AO × plantilla de comando, porque eso es lo que cambia cuando AO cambia |
| (2) Timeout / 429-500 / 401-403 / vacío o incompleto | Timeout y 5xx/ocupado → TRANSIENT → `DaemonOffline`: tick termina sin Telegram y sin tocar estado; se reintenta en 60 s. 401/403 → REJECTED → igual que offline (nada se marca). Vacío o JSON roto o campo obligatorio ausente → CONTRACT → `CliContractError` + un Telegram por `keys.drift` (deduplicado en `sent_keys`, encolado si Telegram falla). `--version` fallido → versión `unknown` (como hoy) |
| (3) Pieza apagada | Daemon caído o binario ausente → OFFLINE → igual que hoy: silencio, exit 0, reintentos `EARLY` de la cola sí corren (no dependen de AO) |
| (4) Modos / día / reinicio | Dry-run: no toca estado ni cola. `--only-project`: irrelevante (global). Silencio y cuota: no se evalúan sin foto. Sin lógica de calendario: nada caduca por cambio de día (TTL de 7 días por marca de tiempo UTC). Reinicio a mitad: no hubo escritura antes de la lectura salvo los reintentos `EARLY`, que guardan tras cada Telegram |
| (5) Pruebas | `test_lector.py::test_daemon_offline_on_nonzero_status_or_not_ready_state` (`read_foto`), `test_timbre.py::test_daemon_offline_is_silent_exit_zero_with_zero_telegram` (`run_tick`), `test_timbre.py::test_cli_contract_error_fail_closed_and_deduped_telegram` (`run_tick`), `test_timbre.py::test_cli_exit_code_2_daemon_offline` (`main`); *nueva* PR1 `test_ao_client.py::TestOneClassification::test_every_caller_sees_a_timeout_as_transient` (`read_foto`, `check_project_rules`, `sync_project_rules`) |

### 6.2 AO CLI, lecturas por proyecto y sesión (`ao project get`, `ao session get`, `ao review ls`, ítems de `ao session ls`)

| Punto | Respuesta |
| --- | --- |
| (1) Nivel | Proyecto. Los hechos se calculan por proyecto y con datos parciales de un proyecto se pueden fabricar hechos falsos (F5 "trabajo pendiente", F9 de una sesión que reaparece); con datos de otro proyecto no. Valores desconocidos se miden por campo (rol, actividad, estado de turno, estado de revisión) y degradan a `unknown` sin bloquear |
| (2) Timeout / 429-500 / 401-403 / vacío o incompleto | TRANSIENT, MISSING (sesión que desapareció entre `ls` y `get`), REJECTED → hueco `PROJECT`, sin Telegram, se reintenta el próximo tick; el tercer TRANSIENT por ítem del tick → `DaemonOffline` (acota el tick si el daemon cuelga). Un hueco que dura ≥ 10 min, por cualquier motivo, contrato incluido → un aviso por episodio (§3.4). CONTRACT (JSON roto, `turns` que no es lista, `--cap` desconocido) → hueco `PROJECT` + una alerta por `keys.drift` (plantilla con `<session>`, sin id: B2). Transcript sin turnos → reintento con ventana 120 (como hoy). "No durable transcript" → sesión sin transcript, no es hueco (como hoy) |
| (3) Pieza apagada | OFFLINE en cualquiera → `DaemonOffline` del tick (AO caído es global) |
| (4) Modos / día / reinicio | Un proyecto con hueco = proyecto fuera de `--only-project`: su cuota no cambia, sus despertares no se confirman, sus alertas de cola esperan, su línea base y sus memos F7 no avanzan (los memos sí caducan a los 900 s, como hoy para proyectos excluidos). Al volver a leerse, sigue donde estaba: nada queda atorado porque el siguiente tick lo re-evalúa entero. Silencio y cuota se aplican igual que hoy a los proyectos leídos |
| (5) Pruebas | *nuevas* PR2 en `tests/test_tick_isolation.py`, una por caso de `evidencia/b1_b2_b3.py`: `test_unknown_role_is_ignored_and_both_projects_are_read` (`read_foto`), `test_missing_activity_degrades_to_unknown` (`read_foto`), `test_a_vanished_worker_skips_only_its_project` (`run_tick`: el otro proyecto recibe su F1), `test_a_failed_session_get_skips_only_its_project` (`run_tick`), `test_drift_alert_sounds_once_per_template_not_per_session` (`run_tick`, dos ticks, dos sesiones: ≤ 1 Telegram), `test_a_session_that_reads_again_is_not_announced_as_new` (`run_tick`), `test_three_transient_items_stop_the_tick_as_offline` (`run_tick`), `test_a_project_blind_for_10_minutes_sounds_once_per_episode` (`run_tick`), `test_a_second_project_in_an_already_reported_drift_still_sounds_unreadable` (`run_tick`: con la clave de deriva de esa plantilla ya `sent`, un segundo proyecto con hueco de contrato durante 11 ticks produce exactamente 1 Telegram, con clave `unreadable:`; P1-1); se reescriben las que hoy fijan el aborto total (§7, PR2) |

### 6.3 AO CLI, escrituras (`ao send --steer`, `--recover-only`, `ao project set-config`)

| Punto | Respuesta |
| --- | --- |
| (1) Nivel | Aviso (notice) con su `client_message_id = sha256(notice_key)[:24]`; cada hecho del aviso tiene su `Mark`. La racha y la escalada se miden por proyecto, porque es el coordinador del proyecto quien no responde. `set-config` por proyecto |
| (2) Timeout / 429-500 / 401-403 / vacío o incompleto | Igual que hoy: antes de enviar se escribe `pending_send` con el cid (write-ahead, `checkpoint`). Cualquier rc ≠ 0 → `send_error`, las marcas quedan `pending_send`, F2b se difiere; el próximo tick usa `--recover-only` con el mismo cid. Recover con "cid not found" o 2 fallos → se rinde y envía de nuevo en esa iteración. Un 401/403 no marca nada como entregado ni perdido. `set-config` rc ≠ 0: TRANSIENT/OFFLINE → `DaemonOffline` (B3), resto contrato; la regla no se marca aplicada |
| (3) Pieza apagada | Coordinador sin turno libre (`activity != idle`) → `deferred_active`/`deferred_not_idle`, nada se marca; coordinador terminado → `ActionGuard` lo bloquea y el hecho dirigido a David (F4) sigue su camino |
| (4) Modos / día / reinicio | Dry-run: `DryOutlet` registra `dry_run_ao_send`/`dry_run_recover_only` con el argv y no escribe nada. Silencio: el aviso no sale (F2b se consume, F9/F7 esperan: tabla §3.5). Cuota: solo sale el sondeo `Q_quota_back` y F4. Reinicio entre write-ahead y envío: el próximo tick recupera con `--recover-only` (no duplica); reinicio entre envío y `confirm`: igual |
| (5) Pruebas | `test_timbre.py::test_crash_recovery_uses_recover_only_without_second_message`, `::test_a_grouped_notice_lost_in_flight_is_recovered_once`, `::test_a_recovered_group_covers_the_facts_missing_from_that_tick`, `::test_two_unanswered_alerts_escalates_and_silences_on_third`, `::test_recovering_a_lost_cut_covers_the_spell_it_was_sent_with` (todas `run_tick`); `test_rules.py::test_sync_dry_run_returns_exact_argv_without_calling_set_config` (`sync_project_rules`); *nueva* PR1 `test_rules.py::test_a_set_config_timeout_is_offline_not_contract` (`sync_project_rules`, `main`) |

### 6.4 `ao.db` (reportes pendientes, `mode=ro`)

| Punto | Respuesta |
| --- | --- |
| (1) Nivel | Reporte (id). El F8 se mide por trabajador con el reporte más nuevo no visto por el coordinador, porque la clave del episodio es el id del reporte |
| (2) Timeout / 429-500 / 401-403 / vacío o incompleto | Base bloqueada (timeout 3 s), error SQLite o permiso → hueco `REPORTS` + evento `reports_unreadable`; F8 ciego ese tick, sin Telegram; se reintenta el próximo tick. Filas mal formadas → se saltan (como hoy). Sin `dataDir` o sin archivo → sin reportes y sin error (como hoy) |
| (3) Pieza apagada | Nunca detiene el tick; jamás se abre en escritura |
| (4) Modos / día / reinicio | Dry-run, `--only-project`, silencio y cuota se aplican al F8 resultante como a cualquier hecho. Nada persistente depende de esta lectura |
| (5) Pruebas | `test_lector.py::TestThePendingReportsRead` (`read_foto`), `test_lector.py::test_no_data_dir_means_no_reports_and_no_error` (`read_foto`), `test_timbre.py::TestTheReportThatNeverWokeAnyone` (`run_tick`) |

Riesgo conocido, no bloqueante (P2, existe hoy): si la base está ilegible justo mientras el coordinador empieza un
turno, ese reporte deja de contar como no visto y su F8 no suena. Requiere dos condiciones a la vez.

### 6.5 `gh pr list`

| Punto | Respuesta |
| --- | --- |
| (1) Nivel | Repo → los proyectos que lo comparten; el CI por PR × cabeza, porque la clave F2b lleva cabeza y estado |
| (2) Timeout / 429-500 / 401-403 / vacío o incompleto | Cualquier rc ≠ 0 (auth 401, límite 403/429, 5xx, timeout 124) o JSON inválido → hueco `PRS` para los proyectos del repo; su línea base de PR no avanza, así ningún borde pending → done se pierde ni se inventa; F2a/F3/F2b de esos proyectos no suenan ese tick; el resto de hechos sí. Sin binario `gh` → hueco `PRS` para todos los repos. **Respuesta incompleta por tope (B7)**: hoy `gh` trae como máximo 30 sin decirlo; con PR-B7, `--limit 200` y una respuesta de exactamente 200 es hueco `PRS`. `[]` válido → no hay PR abiertos |
| (3) Pieza apagada | GitHub caído = lo mismo; AO sigue leyéndose entero |
| (4) Modos / día / reinicio | `--only-project`, cuota: la línea base de PR de esos proyectos también se congela (como hoy). Reinicio: nada se escribió por esta lectura |
| (5) Pruebas | `test_lector.py::test_gh_failure_degrades_gracefully_and_preserves_ao_data` (`read_foto`), `test_timbre.py::test_f2_ci_done_preserved_on_defer_transient_gh_and_only_project` (`run_tick`); *nueva* PR5 `test_baseline.py::test_a_gh_outage_neither_loses_nor_invents_a_ci_edge` (`run_tick`) |

Riesgo conocido, no bloqueante (P2, existe hoy): con `gh` caído, F5 calcula "último movimiento" sin las fechas de
los PR y puede avisar estancamiento antes de tiempo. Queda en un issue de seguimiento.

### 6.6 ssh / Telegram

| Punto | Respuesta |
| --- | --- |
| (1) Nivel | Alerta (fact_key de David). Cada alerta tiene su clave y su fase de reintento |
| (2) Timeout / 429-500 / 401-403 / vacío o incompleto | ssh con `BatchMode` y `ConnectTimeout`; timeout → 124 → no entregado → a la cola. 429/5xx de Telegram → `ok=false` o `http N` → cola, reintento cada tick. 401/403 (token malo) o clave ssh rechazada → cola indefinida, `david_retry_failed` cada tick, nada se marca entregado ni perdido. Respuesta vacía o no JSON → excepción en el script remoto → exit 1 → cola |
| (3) Pieza apagada | `goncloud` caído: igual que timeout. La cola sobrevive reinicios porque vive en `state.json` |
| (4) Modos / día / reinicio | Dry-run: `dry_run_notify_david`, nada en cola. Silencio: las alertas del proyecto en cola se descartan con `david_alert_dropped_silenced` (como hoy). Cuota: F5 en cola de un proyecto en espera se descarta (`david_alert_dropped_quota_wait`); el aviso de cuota en cola espera coordinador vivo. Reinicio tras un Telegram entregado y antes de guardar: `checkpoint()` corre inmediatamente después de cada `notify` (igual que hoy); la ventana restante puede duplicar un Telegram (P2, existe hoy) |
| (5) Pruebas | `test_timbre.py::test_f4_and_f5_notify_david_directly_and_retry_pending_alerts`, `::test_successful_retry_of_a_waiting_alert_is_not_sent_again`, `::test_silencing_after_a_failed_alert_stops_the_retry` (todas `run_tick`); `TestQuotaWakeAndReplay` (`run_tick`) |

### 6.7 Archivos de estado (`state.json`, `silence.json`, `repo_cache.json`, `events.jsonl`, marcador de corrupción, `reglas/*.json`)

| Punto | Respuesta |
| --- | --- |
| (1) Nivel | Archivo. `state.json` es un solo documento atómico (antes eran dos: estado y foto, guardados por separado) |
| (2) Timeout / 429-500 / 401-403 / vacío o incompleto | JSON ilegible o no objeto en `state.json`/`silence.json` → `StateCorruptionError` → tick `state_error`, un Telegram por huella del archivo, nada se sobreescribe (como hoy). Entradas de `sent_keys` que son objeto se conservan aunque les falten campos o traigan campos desconocidos (carga tolerante, como hoy; descartar una marca `sent` sería reenviar); en el resto de piezas, los ítems inválidos se descartan por entrada, como hoy. `version` desconocida (> 2) → `state_error`, nunca se interpreta a ciegas. Permiso denegado al escribir → excepción → el tick falla visible en `task.stderr.log` sin marcar nada entregado (la marca solo existe en memoria). `repo_cache.json` corrupto → caché vacía (como hoy) |
| (3) Pieza apagada | Disco lleno: `atomic_write_json` falla antes del `os.replace`; el archivo anterior queda intacto |
| (4) Modos / día / reinicio | Dry-run: no crea directorio, caché ni eventos (como hoy, `test_tick_dry_run_does_not_create_repo_cache_json`). Migración: cargar no toca disco; solo el primer guardado de un tick real escribe, en el orden fijo de §4.3 (copia v1 → v2 → mover la foto). Un tick que no guarda deja todo como estaba, y la carga siguiente repite la misma migración. Cargar v2 no migra. `silence rm` toma el candado y resetea `Attention` vía `Ledger` (una puerta). Reinicio a mitad de escritura: `os.replace` es atómico |
| (5) Pruebas | `test_timbre.py::test_corrupt_state_or_silence_fails_closed_without_sending_or_overwriting`, `::test_corrupt_state_telegram_alert_deduped_across_ticks_and_clears_on_recovery` (`run_tick`), `::test_silence_cli_handles_corrupt_files_with_exit_state_error` (`main`); *nuevas* PR4 `test_ledger.py::test_live_states_keep_their_v1_shape` y PR5 `test_ledger.py::test_v1_to_v2_round_trip_on_the_three_machines`, `test_ledger.py::test_a_first_tick_that_does_not_save_loses_no_pending_edge` (`run_tick`), `test_ledger.py::test_unknown_version_is_a_state_error` (`run_tick`) |

### 6.8 Candado

| Punto | Respuesta |
| --- | --- |
| (1) Nivel | Directorio de estado (una instancia por máquina y `state_dir`) |
| (2) Timeout / 429-500 / 401-403 / vacío o incompleto | No bloqueante: si otro lo tiene → `busy`, exit 0, se reintenta en 60 s. No se puede abrir el archivo (permiso) → excepción visible en el registro, como hoy (no se corre sin candado y no se disfraza de `busy`; nota 15) |
| (3) Pieza apagada | Un tick colgado retiene el candado mientras viva (igual que hoy con PID vivo); los timeouts de cada comando (10/15 s) acotan cuánto |
| (4) Modos / día / reinicio | Dry-run no toma candado (como hoy). El proceso que muere suelta el candado al instante (el SO lo libera): no hay candado viejo que detectar. PID reciclado ya no puede bloquear 5 min. Despliegue del PR9: se detiene la tarea antes de cambiar (procedimiento §8) para que nunca convivan el candado viejo y el nuevo |
| (5) Pruebas | *nuevas* PR9 `test_store.py::test_a_dead_holder_releases_the_lock_at_once` (subproceso que toma el candado y muere; `main(["silence","add",...])` lo obtiene), `test_store.py::test_a_reused_pid_never_blocks_the_tick` (`run_tick`; hoy falla: `PidLock` ve el PID vivo y devuelve `busy`), `test_timbre.py::test_silence_mutations_respect_tick_pidlock_without_overwriting_state` (`main`, se conserva renombrada) |

---

## 7. Secuencia de PRs

Reglas comunes: cada PR verde con la suite completa; cada uno se puede desplegar solo; la red de reproducción
(PR0) corre en cada uno; al entregar se muestra la salida de la prueba clave fallando en la base del PR y pasando en
la cabeza. Revisores: `ai-review` + revisor asignado; tope de 3 rondas + 1 relevo según la política de David.
Skills: `architect` en PR5, PR6, PR7 y PR8 antes de codear; `principle-attack-the-premise` en el relevo.

**PR-P: este plan** (docs, sin código). `docs/plans/2026-11-29-rediseno/plan.md` + veredicto escrito de un modelo fuerte
distinto contra la matriz §6. Tope 3 rondas sobre el plan. Ningún PR de código empieza sin este veredicto.

**PR0: red de reproducción y doble único** (solo pruebas y herramientas).
- `tests/support/ao_world.py`: un doble para AO, `gh`, `ao.db` y notificador. Convive con los tres viejos; cada PR
  siguiente migra las pruebas que toca.
- `tests/replay/scenarios.py`: generador con semilla de mundos de varios ticks (sesiones que aparecen y terminan,
  actividad que cambia, turnos con corte, cuota o saldo, CI que transiciona, reportes, envíos que fallan, Telegram
  que falla, `silence add/rm`, `--only-project`, dry-run). Por defecto **excluye** los disparadores de B1-B3.
- `tools/replay_diff.py --base c46fabe --seeds N [--cut-migration K]`: crea un worktree de la base, corre cada
  escenario en dos subprocesos `python -I` (uno por árbol, ambos con el doble de la cabeza) y compara la traza
  de acciones externas por tick: argv de `ao send` (sesión, cid, mensaje), argv de recover, texto de cada Telegram,
  altas de silencio y `status`. Con `--cut-migration K` corre la base K ticks y la cabeza el resto sobre el mismo
  `state_dir`: prueba directa de "la migración no reenvía ni pierde". Con `--reverse K` (injerto del candidato 1)
  corre la cabeza K ticks y después `c46fabe` sobre el mismo `state_dir` (tras `export-v1` y también sin exportar,
  la reversión de emergencia de §4.4): ninguna acción repetida ni perdida salvo las que §4.4 declara. Variante (d),
  ida y vuelta: cabeza → merge del PR4 → cabeza (nota 7 de la ronda 2). Los escenarios incluyen saltos de reloj de
  más de 7 días (nota 21 de la ronda 1).
- `tools/dup_sends.py <events.jsonl> --since <ts>`: busca una `fact_key` con dos `sent` o dos `notified_david`
  (se usa en el despliegue de la ola 2, §8).
- `tests/test_replay_golden.py`: 50 semillas fijas con sus trazas grabadas de `c46fabe` en
  `tests/replay/golden/` (corre en la suite; < 10 s estimado).
- `tests/fixtures/state/`: copias **redactadas** de `state.json` y `last_foto.json` de las 3 máquinas (ids
  sustituidos, sin textos de clientes, tipos de contenedor intactos). Requiere que el coordinador de cada máquina las
  extraiga; si una falta, el PR avanza con las disponibles y deja un issue.
- Falla antes / pasa después: la red se demuestra con 3 mutaciones inyectadas en una rama descartable (cid de 23
  hex, desactivar la reproducción de F7, invertir la regla `kind_label != "Q_quota_back"`): las tres la ponen roja;
  limpia, verde. Se pega la salida.
- Riesgo: nulo en producción. Revertir: borrar. Despliegue: no requiere.

**PR1: `AoClient` y una sola clasificación (B3)**.
- `timbre/ao.py`; `lector` y `rules` lo usan; se borran los duplicados de `rules.py`.
- Falla antes: `test_ao_client.py::TestOneClassification::test_every_caller_sees_a_timeout_as_transient`
  (`check_project_rules` devuelve hoy `CliContractError`); `test_rules.py::test_a_set_config_timeout_is_offline_not_contract`
  (`main(["rules","sync",...])` hoy sale con 3, nuevo con 2).
- Igualdad: red de reproducción verde; diferencias declaradas solo B3 y `rc 126` (§5).
- Riesgo: bajo. Revertir: `git revert`. Despliegue: ola 1.

**PR2: aislamiento por proyecto y sesión (B1) y alerta de deriva deduplicada (B2)**.
- `ReadGap` y `Foto.gaps` (con `from_dict` que acepta fotos viejas); lector por proyecto/sesión; `run_tick` usa
  `processed = only_projects ∩ leídos` por el **mismo** camino que hoy usa `--only-project` (integración mínima;
  la reestructura llega en PR7-PR8); `_merge_last_foto` conserva los ids de ítems ilegibles (las sesiones de proyectos no
  procesados se siguen refrescando, como hoy). `keys.drift` con plantilla. `unreadable_since` entra como clave nueva
  del v1 (`TimbreState`) y pasa al `Ledger` en el PR4.
- Falla antes: las 9 pruebas de `tests/test_tick_isolation.py` (§6.2) con los casos B-F de `evidencia/b1_b2_b3.py`
  (`cli_contract_error` y 2 Telegram hoy).
- Pruebas que cambian porque fijaban el bug (se reescriben con el comportamiento nuevo, explicado en el PR):
  `test_lector.py::test_cli_contract_error_fail_closed_when_required_session_fields_missing`,
  `::test_project_id_contract_drift_and_malformed_standalone_fail_closed`,
  `::test_contract_error_keeps_known_session_and_project`, `::test_turns_present_but_not_a_list_fails_closed_without_retry`,
  `::test_retry_window_with_unknown_option_still_fails_closed`,
  `::test_non_string_or_empty_review_status_still_returns_contract_error`,
  `test_timbre.py::test_contract_alert_names_machine_project_and_session_in_plain_spanish` (texto nuevo para huecos).
- Igualdad: red verde con escenarios sin huecos; con `--include-gaps` las únicas diferencias son proyectos que
  ahora sí se procesan.
- Riesgo: medio (cambia qué se lee). Revertir: `git revert`. Despliegue: ola 1, con ensayo en sombra (§8).

**PR3: detector por reglas y claves en un módulo** (puro).
- `keys.py`, `Hecho.pr_number`, `_fact()`, una función por regla, `NOTICE_PREFIX`/`MAX_NOTICE_LEN` en `models`,
  `notice.fit_body`, y la tabla `KINDS` (§3.5), que entra aquí y desde este PR es la única fuente por tipo de hecho. `detect_with_held` se queda como alias interno hasta PR5.
- Falla antes: `test_detector.py::test_ci_facts_carry_their_pr_number` (`detect`: `pr_number` no existe);
  `test_architecture.py::test_notice_prefix_has_one_source` (lint AST: el literal `[TIMBRE]` solo en `models.py`; hoy
  está en 4 módulos: `guard.py:26`, `dispatch.py:87`, `detector.py:120` y `:152`, `rules.py:454`); `test_keys.py` fija cada formato con un literal tomado de `sent_keys` reales redactados.
- Igualdad: red verde; `test_detector.py` sin cambios de aserciones.
- Riesgo: bajo. Revertir: `git revert`. Despliegue: ola 1.

**PR4: estado tipado con la misma forma JSON; código muerto fuera**.
- `ledger.py` con `Marks`, `AlertQueue`, `Attention`, `QuotaBook` tipados; serializa **la misma forma v1** (sin
  `hourly_sends` ni los 3 campos muertos de `QuotaWait`: el código viejo los tolera). Se borran tope horario,
  `parse_quota_resume`, `run_subprocess`, `_extract_failed_gh_repos`. Nadie fuera de `ledger.py` indexa
  `sent_keys`. El PR4 **siempre escribe `version: 1`** y lee 1 y 2 (§4.4). `QueuedAlert` lleva `sticky` (nota 21). El
  lint de AGENTS.md pasa a obligatorio.
- Falla antes: `test_ledger.py::test_live_states_keep_their_v1_shape` (cargar y guardar las copias redactadas da el
  mismo JSON menos los campos muertos; la API no existe en la base);
  `test_architecture.py::test_only_the_ledger_touches_persistent_maps` (lint AST: subíndices de `sent_keys`,
  `pending_david_alerts`, etc. solo en `ledger.py`; hoy hay decenas en `dispatch.py`).
- Pruebas que cambian: las unas 145 líneas de `test_timbre.py` que nombran campos internos del estado (medido con
  `grep` de `sent_keys`, `pending_david_alerts`, `last_alert_check`, `unanswered_streak`, `quota_wait`,
  `covered_idle`, `pending_cuts`, `notified_nonstandard`, `hourly_sends`, `ignored_failed_turns`) pasan a sembrar estado escribiendo
  JSON v1 (que el cargador acepta) y a afirmar por la API del ledger o por envíos observables.
- Igualdad: red verde; `--cut-migration` en 10 puntos de corte verde; y en todos los escenarios de la red el
  `state.json` escrito es **byte a byte igual** al de `c46fabe` salvo los campos muertos declarados (se comprueba con
  `cmp` sobre la salida normalizada; injerto del candidato 2). Así este PR solo cambia quién escribe, no qué.
- Riesgo: medio-bajo (sin cambio de esquema). Revertir: `git revert` sin exportar (forma v1). Despliegue: ola 2.

**PR5: línea base (`state.json` v2) y fin de la foto adulterada**.
- `Baseline`, `F1Anchor`, `resolve_anchors` pura, `spoken_for`, marcas sticky; migración v1→v2 (§4.3); comando
  `timbre state export-v1`; `detect(foto, baseline=...)`. Se borran `_merge_last_foto`, `_unannounced_workers`,
  `_remember_cuts`, `_is_covered_idle`, `_idle_spell_for`, `_f1_baselines`, `detect_with_held`,
  `load_last_foto`/`save_last_foto` del camino de decisión.
- Falla antes: `test_baseline.py::test_an_unreadable_last_foto_no_longer_loses_a_new_workers_f9` (B6, `run_tick`:
  hoy 0 F9, después 1; `evidencia/b5_b6.py`);
  `test_ledger.py::test_v1_to_v2_round_trip_on_the_three_machines` (`Ledger.load` + `export_v1`);
  `test_baseline.py::test_the_detector_never_receives_an_altered_foto` (`run_tick` con un doble del detector que
  compara la foto recibida con la que devolvió `read_foto`: hoy la "foto anterior" es la fusionada);
  `test_baseline.py::test_a_gh_outage_neither_loses_nor_invents_a_ci_edge` (`run_tick`).
- Igualdad: red verde; `--cut-migration` en todos los puntos de corte de 500 semillas: cero acciones de más o de
  menos. Esta es la prueba de "ninguna migración reenvía ni pierde".
- Riesgo: **alto** (esquema persistente). Revertir: runbook §4.4 completo (detener la tarea, `export-v1` con candado,
  revert hasta el merge del PR4, reinstalar). Despliegue: ola 2 con la tarea detenida antes del `pull`; cada máquina se
  comprueba y se sigue con la siguiente, sin esperas por tiempo (§8). La suite gana semillas fijas con corte de migración por `run_tick`
  (nota 8 de la ronda 1).

**PR6: cuota como máquina de estados pura**.
- `quota.step`/`after_probes`, `QuotaBook`, `AoClient.default_provider` inyectado. Se borran `_apply_quota_waits`,
  `_finalize_quota_backs`, `_notify_quota_entry`, `_quota_timeline` de dispatch.
- Falla antes: `test_quota.py::TestStep::test_a_balance_after_unknown_upgrades_and_notifies_once_more` (`quota.step`
  no existe) y `test_architecture.py::test_quota_wait_changes_only_in_quota` (lint AST: asignaciones a atributos de
  `QuotaWait` solo en `quota.py`).
- Igualdad: `TestQuotaIncidentTransitions`, `TestQuotaWakeAndReplay`, `TestBalanceIsNotQuota` sin cambio de
  aserciones; red verde.
- Riesgo: medio. Revertir: `git revert` (sin cambio de esquema). Despliegue: ola 2.

**PR7: filtros con motivo, cola de Telegram por fases y telemetría**.
- `decide.View`, `HoldReason`, `AlertQueue.due(phase)`, `Telemetry.emit`, alertas de David por una sola función.
- Falla antes: `test_architecture.py::test_only_projects_is_read_in_one_place` (lint: `only_projects` solo en
  `decide.View.of`; hoy 19 lecturas) y `test_timbre.py::test_failed_quota_notice_and_due_probe_wait_for_a_live_coordinator` (existe; se mueve a `test_tick.py`)
  reescrita sobre `AlertQueue.due` por `run_tick` (afirma el orden de Telegrams en un tick con las 3 fases).
- Igualdad: red verde (incluye orden de Telegrams dentro del tick).
- Riesgo: medio. Revertir: `git revert`. Despliegue: ola 3.

**PR8: entrega por `Outlet`, `run_tick` corto y `timbre detect` = `decide()`**.
- `delivery.execute`, `RealOutlet`/`DryOutlet`, `tick.py`; `dispatch.py` se borra; `ActionGuard` a `guard.py`;
  `rules.py` deja de importar dispatch. `execute()` vuelve a mirar marca y cola antes de cada Telegram (nota 16;
  lo cubre `test_f4_and_f5_notify_david_directly_and_retry_pending_alerts`). `checkpoint()` corre antes y después de
  cada acción externa, lo que también acaba con el Telegram repetido cada tick cuando el disco está lleno (nota 24).
- Falla antes: `test_cli.py::test_detect_reproduces_the_dry_run_tick` (`main(["detect","--state-dir",d,"--json"])`
  frente a `main(["tick","--dry-run","--state-dir",d,"--json"])`: mismas claves, cids y motivos; hoy `detect` no
  aplica la memoria) y `test_architecture.py::test_run_tick_fits_on_a_screen` (AST: ≤ 120 líneas; hoy 933) y
  `::test_dry_run_is_decided_in_one_place` (`config.dry_run` solo en `tick.TickEnv`).
- Igualdad: red verde; única diferencia declarada: salida del dry-run tras un despertar confirmado (§3.3).
- Riesgo: medio-alto (toca el camino de envío). Revertir: `git revert`. Despliegue: ola 3 con ensayo en sombra.

**PR9: candado del sistema operativo**.
- `store.OsLock` en `timbre.tick.lock`; se borran `PidLock` y `_default_is_pid_alive`.
- Falla antes: `test_store.py::test_a_reused_pid_never_blocks_the_tick` (B5; `run_tick` devuelve `busy` en la base,
  `evidencia/b5_b6.py`). Windows: `python -m unittest tests.test_store` en Gon-PC antes del merge; si `msvcrt.locking`
  no excluye entre procesos reales, este PR no se fusiona (es independiente de los demás).
- Riesgo: medio en Windows. Revertir: `git revert` con el mismo procedimiento de parada. Despliegue: ola 3, con la
  tarea detenida durante el cambio (§8).

**PR10: CLI, umbrales y cierre**.
- Parser con padres comunes; umbrales solo en `DetectorConfig`; `__init__` reducido a las entradas públicas;
  `AGENTS.md`: tabla de reglas actualizada con los lints nuevos y las filas de huecos y deriva; partir los archivos de
  prueba que queden por encima de 1000 líneas.
- Falla antes: `test_architecture.py::test_thresholds_have_one_source` (los literales 120/600/900 solo en
  `models.DetectorConfig`; hoy en 3 sitios), `::test_no_code_file_exceeds_1000_lines` y
  `::test_agents_md_cites_only_existing_symbols` (injerto del candidato 2: cada `archivo::Clase::prueba` y cada símbolo
  de `timbre/` que cita la tabla "Rules and what enforces them" debe existir; así la tabla no se pudre al mover
  código). Esta última se activa en el PR0 en modo informe y pasa a obligatoria en el PR4 (nota 17); cada PR actualiza las filas de AGENTS.md de los símbolos que mueve.
- Riesgo: bajo. Revertir: `git revert`. Despliegue: ola 3.

**PR-B4 (aprobado por David)**: una escalada por proyecto y tick; el bucle consulta el silencio
recién puesto. Falla antes: `test_tick.py::test_one_escalation_per_project_per_tick` (`run_tick`: hoy 2 Telegram,
script `evidencia/b4.py`). 

**PR-B7 (aprobado por David)**: `gh pr list ... --limit 200` (argv en `lector` y patrón en
`guard._validate_read`); una respuesta de exactamente 200 PR deja hueco `PRS` en ese repo. Falla antes:
`test_lector.py::test_a_repo_at_the_gh_limit_is_a_gap_not_closed_prs` (`read_foto` con 30 PR hoy: los demás se ven
cerrados).

**PR-F2b (aprobado)**: la fila `F2_ci_done` de `KINDS` conserva el borde ante `SILENCED` y `ESCALATED`. Falla
antes: `test_tick.py::test_a_ci_done_during_silence_sounds_after_silence_rm` (`run_tick` + `main(["silence","rm",...])`:
hoy 0 avisos de F2b tras quitar el silencio; después 1, con la misma clave `f2b:`). La red lo marca como
`expected_diff: F2b-silencio`. Va después del PR5.

**PR-ES (aprobado)**: resúmenes de F2a, F2b, F3a y F3b en español claro. Falla antes:
`test_detector.py::test_coordinator_summaries_are_spanish` (`detect`: hoy "PR #N approved on …"). Las claves y los
cids no cambian; la red lo marca como `expected_diff: textos`.

**PR11: limpieza de compatibilidad** (ola 4). En cuanto la ola 3 está desplegada y comprobada en las tres máquinas (David ya
aceptó que no se revierte por detrás del PR5): deja de escribirse `notified_nonstandard` (las marcas sticky son la
única fuente), se borran `migrate_v1`, `export-v1` y la lectura de `version` 1, y se retiran de `respaldos/` las copias
v1 de la migración. Falla antes: `test_architecture.py::test_no_v1_code_paths_remain` (lint AST). Revertir: `git revert`;
hasta ese momento cualquier versión anterior lee el estado (nota 6 de la ronda 2).

**PR-17 (opcional, P2)**: el ancla F1 guarda los ids de turnos del coordinador presentes en la foto del envío; el
despertar es el primer turno que no estaba. Falla antes: prueba de la carrera del issue #17 por `run_tick`.

Un P0/P1 que se reclasifique a P2 en cualquiera de estos PRs queda en un issue con la razón antes del merge.

---

## 8. Despliegue en las 3 máquinas

Tres olas; antes de cada ola, un modelo distinto al implementador audita el diff **acumulado** contra `c46fabe` y
sus P0/P1 siguen la política de rondas.

Sin esperas por tiempo (decisión de David, 2026-11-29): no hay canarios de horas, esperas entre máquinas ni días de
estabilidad. Cada máquina se comprueba (pasos 1, 5 y 6 de abajo) y se sigue con la siguiente; si una comprobación
falla, se revierte esa máquina y la ola se detiene. Es la regla de `rules/orchestrator.md` §Despliegues.

| Ola | PRs | Cambio de esquema | Orden |
| --- | --- | --- | --- |
| 1 | PR0-PR3, PR-B4, PR-B7, PR-ES | No | Mac Mini → MacBook Pro → Gon-PC el mismo día |
| 2 | PR4-PR6 | Sí (PR5) | Mac Mini → MacBook Pro → Gon-PC, cada una comprobada antes de la siguiente |
| 3 | PR7-PR10, PR-F2b | No (PR9 cambia el candado) | Mac Mini → MacBook Pro → Gon-PC, cada una comprobada antes de la siguiente |
| 4 | PR11 | No (deja de admitir revertir por detrás del PR5) | en cuanto la ola 3 está desplegada y comprobada en las tres, mismo orden |

Los cuatro PRs nuevos quedan fuera del tramo que deshace la reversión de la ola 2 (merges de PR5 y PR6). PR-B4, PR-B7
y PR-ES van en la ola 1, antes del PR4. PR-F2b va en la ola 3, después del PR8 (nota 4 de la ronda 2).

Orden de máquinas: la Mac Mini primero como canario y Gon-PC al final porque concentra lo específico de Windows
(msvcrt, pythonw, schtasks). Si al medir con `timbre read` la Mac Mini resultara la de más proyectos vivos, se
cambia el canario por la de menos; la regla es empezar por la de menos tráfico.

Por máquina, en orden:

1. **Ensayo en sombra** (solo lectura, antes de mover producción): copiar el `state_dir` a un directorio temporal;
   correr `tick --dry-run --json --state-dir <copia>` con el código de producción y luego con el del PR, seguidos, 3
   veces, cada vez sobre una copia nueva del `state_dir` vivo. Comparar las acciones reales anunciadas (clave,
   client_message_id y texto), no los nombres de los eventos `dry_run_*` (nota 12). En la ola 2 el ensayo de Gon-PC
   (256 marcas, campo `nota`) es obligatorio antes de tocar cualquier máquina, aunque el canario sea otra. Diferencias que persisten en las 3 corridas y no
   están declaradas → no se despliega.
2. **Toda la ola 2** (P1-3) y el PR9: `python -m timbre autostart uninstall --json` y comprobar que no corre ningún tick (`pgrep -f "timbre"`
   en macOS, `Get-Process pythonw` en Gon-PC) antes de seguir.
3. `git -C <producción> fetch origin && git -C <producción> checkout main && git -C <producción> pull --ff-only`.
4. `autostart install` desde la carpeta de producción (AGENTS.md, paso 3).
5. Comprobar el siguiente tick: `commit=<sha>` igual a `git -C <producción> rev-parse HEAD` y `status=ok`.
6. Solo ola 2: `tools/dup_sends.py <state_dir>/events.jsonl --since <hora del despliegue>` no encuentra ninguna
   `fact_key` con dos eventos `sent`, ni un `notified_david` repetido para la misma clave; y `respaldos/state.v1.*.json`
   existe.

Reversión por ola: olas 1 y 3, `git revert` del merge en `main` y repetir pasos 3-5. Ola 2: el runbook de §4.4
completo (detener la tarea, `export-v1` con candado, revert hasta el merge del PR4, reinstalar). Nunca exportar con
la tarea corriendo.

Desde la ola 2, el CLI operativo (`silence`, `state`, `rules`) se corre siempre desde la carpeta de producción, nunca
desde la de construcción (que puede estar en otra rama). Una línea nueva en AGENTS.md lo dice (nota 5 de la ronda 1).

---

## 9. Tamaños estimados y qué se borra

Medidos hoy con `wc -l`; los objetivos son **estimaciones**.

| Módulo | Hoy | Objetivo (est.) |
| --- | --- | --- |
| `dispatch.py` | 2431 | 0 (se reparte en `decide` 380, `delivery` 480, `tick` 260) |
| `lector.py` | 1567 | 850 (+ `ao.py` 280) |
| `cli.py` | 947 | 760 |
| `state.py` | 711 | 0 (se reparte en `ledger` 600 y `store` 300) |
| `detector.py` | 689 | 620 |
| `rules.py` | 599 | 430 |
| `models.py` | 587 | 520 |
| `guard.py` | 575 | 540 |
| `autostart.py` | 266 | 266 |
| `quota.py` | 245 | 520 (recibe la máquina de estados y `QuotaWait`) |
| `__init__.py` | 169 | 60 |
| `source.py` | 90 | 90 |
| `keys.py` | — | 90 |
| **Total** | **8 876** | **≈ 7 050** (≈ −1 800, −20 %) |

Funciones: `run_tick` 933 → ≤ 120; `read_foto` 444 → ≤ 90; `detect_with_held` 388 → `detect` ≤ 60 + 8 reglas de
≤ 70; `_apply_quota_waits` 240 → `quota.step` ≤ 150 dividido en entrada, salida y adopción de hora; `PidLock` 143 →
`OsLock` ≈ 40. Ningún archivo de código por encima de 1000 líneas; las pruebas también se parten (hoy
`test_timbre.py` 7928, `test_lector.py` 3091, `test_detector.py` 1971) por tema: tick y cuota, cortes, F9 y línea
base, reportes, CLI, estado.

Conceptos que dejan de existir: foto adulterada, `last_foto.json` como entrada, `pending_cuts`, `covered_idle`
(mapa y campo), `notified_nonstandard`, `hourly_sends` y tope horario, `deferred_ci_prs`, `detect_with_held`,
`run_subprocess`, `PidLock`, copias de clasificación de AO, 3 dobles de AO, 18 de los 19 chequeos de
`only_projects`, 18 de las 19 ramas de dry-run; los 9 `state.save` dispersos pasan a un único `checkpoint()` dentro del `Outlet`.

---

## 10. Alternativas consideradas y rechazadas

- **Forma A, bandeja única de hechos**: rechazada en §2. La revalidación de F2b obliga a re-detectar fuera del
  detector y la línea base congelada de proyectos pausados se pierde, lo que cambia avisos.
- **Conservar `last_foto.json` y solo renombrar la foto fusionada como otro tipo**: menos trabajo, pero mantiene dos
  archivos guardados por separado (no atómicos entre sí) y 72 KB de datos que el detector no usa para guardar dos
  conjuntos.
- **Estado derivado de `events.jsonl` (event sourcing)**: los eventos son telemetría con pérdidas, crecen sin
  límite (271 KB en esta máquina) y reconstruir en cada tick cuesta más que guardar el resultado.
- **Plan de acciones 100 % puro, sin dependencias dentro del tick**: la escalada depende de envíos anteriores del
  mismo tick y el recover que se rinde cae al envío nuevo; forzarlos a un plan puro exige simular resultados. Se
  quedan en `execute()`, en un solo sitio.
- **Unificar ya la regla de F2b bajo silencio con la de F9/F7**: más simple, pero cambia avisos (un CI terminado
  durante el silencio sonaría al quitarlo). David la aprobó después: PR-F2b.
- **Meter `silence.json` en `state.json`**: un archivo menos, pero cambia un formato que el usuario edita por CLI y
  complica revertir. Se deja aparte y `silence rm` resetea `Attention` por la API del ledger.
- **Arreglar B1 abortando solo el proyecto ante cualquier rareza, incluido un rol desconocido**: un rol nuevo en
  todas las sesiones tras una actualización de AO dejaría mudos todos los proyectos. Los valores desconocidos
  degradan; solo lo ilegible congela el proyecto.
- **Doble escritura v1 + v2 durante una versión para revertir**: más código temporal; la exportación explícita con
  prueba de ida y vuelta da la misma garantía.

---

## 11. Decisiones de David (tomadas el 2026-11-29)

David respondió "sí a todo". Con eso:

1. **Aprobados los cambios declarados en §5** además de B1-B3: `rc 126`, `project get` transitorio por proyecto,
   salida del dry-run, evento `f1_covered_by_cut`, forma de `timbre read --json`, aviso de proyecto sin revisar,
   tres transitorios → offline, B5 y B6.
2. **B4 se arregla**: PR-B4.
3. **B7 se arregla con `--limit 200`**: PR-B7.
4. **Umbral del aviso de proyecto sin revisar: 10 min.**
5. **F2b bajo silencio se unifica con F9/F7**: un CI terminado durante el silencio (o en el tick de una escalada)
   conserva su evidencia y suena al quitar el silencio, mientras su cabeza y su estado de CI sigan siendo los
   mismos. En la tabla `KINDS` es una fila: `F2_ci_done.keeps_edge_on` pasa a `_EDGE_KEPT_ALWAYS`. Va en su propio PR
   (PR-F2b), después del PR5, para que la red lo muestre como única diferencia declarada.
6. **Resúmenes de F2 y F3 en español**: PR-ES, solo textos. El `client_message_id` sale de la clave, no del texto,
   así que no cambia ninguna deduplicación. (El resumen de F5 a David nunca se envía: David recibe un texto fijo en
   español; queda igual.)
7. **Copias del estado de las 3 máquinas: obtenidas.** Se leyeron por SSH en modo solo lectura (Mac Mini, Gon-PC) y
   en local (MacBook Pro), y se redactaron. Datos medidos que el plan tiene en cuenta:
   - Gon-PC: 256 marcas, 9 de ellas `cli_drift` (B2 en producción) y un campo desconocido `nota` en algunas
     entradas, que la carga tolerante conserva.
   - Mac Mini: 7 marcas.
   - MacBook Pro: 169 marcas.
   - Las tres cargan con el código actual y cumplen `client_message_id = sha256(clave)[:24]` tras la redacción.

   El redactor entra al PR0 como herramienta (`tools/redact_state.py`), con una prueba que exige que toda hoja de
   texto de `tests/fixtures/state/` cumpla un patrón neutro (alias `proj-N`, `sess-N`, `turn-N`, `sha-N`,
   `machine-*`, `<redactado>`, fechas, números) (nota 18).

Ninguna decisión queda pendiente para empezar.

P2 que quedan en issues de seguimiento: `ignored_failed_turns` sin poda; marcas sticky sin poda; F5 adelantado con
`gh` caído; F8 perdido si `ao.db` está ilegible justo en el turno del coordinador; Telegram duplicado si el proceso
muere entre el envío y el guardado; reintento de Telegram sin respetar `retry_after` de 429; issue #17.

---

## 12. Nota de síntesis (arena)

- **Candidatos**: 1 (Opus), 2 (Sonnet), 3 (Opus). Los tres entregaron; ninguno se cayó. Los candidatos 1 y 3
  abrieron sin querer la rúbrica de calificación al listar la carpeta y lo declararon; se tuvo en cuenta al elegir
  (el candidato 2, que no la vio, quedó a medio punto).
- **Juez cruzado**: no se corrió. La regla pide un juez de otro proveedor y no había ninguno disponible; Fable se
  reservó como revisor independiente del plan (§13) para que no revise ideas propias.
- **Convergencia**: los tres llegaron por separado al mismo núcleo: un solo cliente de AO con una sola clasificación
  de fallos; aislar el proyecto con hueco por el mismo camino que `--only-project`; clave de deriva por plantilla sin
  ids; un `Ledger` como dueño único de la memoria de entrega; la memoria de borde como entrada tipada del detector en
  vez de una foto adulterada; la cuota como función pura; el dry-run como otro canal; una red de reproducción
  diferencial contra `c46fabe`; lints de estructura; candado del SO. Esa convergencia es la señal más fuerte del plan.
- **Base: candidato 3.** Fronteras más limpias: `decide()` puro que también usa `timbre detect`, sub-dueños del
  ledger (`Marks`, `AlertQueue`, `Attention`, `QuotaBook`) con lints que impiden tocar el estado desde fuera, y es
  el que más conceptos borra (`pending_cuts`, `covered_idle`, `notified_nonstandard` como mapa aparte).
- **Injertos** (cada uno reescrito para que encaje en la base, no pegado):
  - Candidato 2: tabla `KINDS` con una fila por tipo de hecho (§3.5), que sustituye a cuatro reglas dispersas.
  - Candidato 2: `TRANSIENT_ITEM_LIMIT` (3 transitorios por ítem en un tick → `DaemonOffline`, §3.2), que resuelve
    la objeción del candidato 1 a que un daemon colgado alargue el tick.
  - Candidato 1: aviso de proyecto sin revisar ≥ 10 min por episodio (§3.4).
  - Candidato 1: B5 (PID reutilizado) y B6 (`last_foto.json` ilegible), con su script y su prueba.
  - Candidato 1: compatibilidad inversa `--reverse K` en `tools/replay_diff.py` (PR0).
  - Candidato 1: `last_alert_check.orch_last_at` es campo muerto.
  - Candidato 2: `state.json` byte a byte igual en el PR de estado tipado (PR4).
  - Candidato 2: lint que impide que `AGENTS.md` cite símbolos inexistentes (PR10).
  - Candidato 2: B7 (`gh pr list` truncado a 30) y PR-B7.
- **Rechazado y por qué**:
  - Formato de estado completamente nuevo con el silencio dentro (candidato 2): revertir sale más caro y no borra
    más conceptos que la base, que conserva los nombres v1 de lo que no cambia.
  - Degradar por sesión en lugar de por proyecto (candidato 2): una sesión invisible altera F4, F5 y F9 del
    proyecto.
  - Un timeout por ítem que detenga el tick al primer intento (candidato 1): devuelve el aborto total de B1 por
    una sola sesión lenta.
  - Hora de Vancouver como P2 (candidato 1): en esta máquina `ZoneInfo("America/Vancouver")` da UTC−7 el
    2026-11-23, que es el mismo valor que el respaldo. El hallazgo no se sostiene y no entra.
- **Verificación** (fase F): ver §14.

## 13. Revisión de este plan

Según la política de David para cambios con riesgo, este plan va en su propio PR sin código. Un modelo fuerte
distinto al que lo escribió (Fable) lo ataca contra la matriz de §6 y deja su veredicto escrito en el PR. El tope es
de 3 rondas. Solo bloquea un hueco que causaría un P0/P1. Si tras el tope queda uno, el plan pasa a Draft y se sigue
con otra tarea. La aprobación de David cubre qué se hace y su alcance, más las decisiones de §11. No reemplaza ese
veredicto. Ningún PR de código empieza sin los dos.

## 14. Verificación del plan (fase F)

Hecha antes de abrir este PR, sobre `c46fabe`:

- Suite: 316 pruebas verdes, sin cambios de código (este PR solo añade `docs/plans/`).
- Evidencia ejecutada desde la raíz, con estas salidas:
  - `evidencia/b1_b2_b3.py`: casos B–E dan `CliContractError` y F da 2 Telegrams. En G, `lector` dice
    `DaemonOffline` y `rules` dice `CliContractError`.
  - `evidencia/b4.py`: `telegrams: 2`.
  - `evidencia/b5_b6.py`: `PID reused, 1h old lock -> acquired: False`; `F9 sends = 1` con la foto sana frente a
    `F9 sends = 0` con la foto dañada.
  - B7: `gh pr list --help` muestra `--limit int ... (default 30)`.
- Las 32 pruebas que el plan da por existentes existen en `tests/` (comprobado con `grep` de `def`/`class`). Las
  demás que nombra están marcadas como nuevas, en «Falla antes» o *nueva*.
- Se corrigieron tres afirmaciones del candidato base que no se sostenían:
  - el conteo de referencias a campos internos en las pruebas (unas 145 líneas, no 97);
  - "candado ya probado en Gon-PC" (no está comprobado; pasa a prueba obligatoria en el PR9);
  - el nombre de una prueba existente de la cola de cuota.
- `last_alert_check[pid].orch_last_at` es campo muerto: `grep` muestra que solo se escribe (`dispatch.py:2198`,
  `:2362`).
- Lo que no se pudo comprobar queda marcado donde importa:
  - que AO deduplique `ao send` por `--client-message-id`;
  - el texto de "sesión no encontrada" de AO;
  - `msvcrt.locking` entre procesos en Windows;
  - el `state.json` de Gon-PC y de la Mac Mini (PR0 pide copias redactadas).

## 15. Respuesta a la ronda 1 de Fable

Veredicto de la ronda 1: CAMBIOS REQUERIDOS, con 2 P1 y ningún P0 (publicado íntegro en el PR #20). Las sondas
de Fable se volvieron a correr antes de corregir y dan sus salidas (`p4`: 1 Telegram y luego 2; `p5`: un F9 en
`pending_send` con ancla y sin sesión en la foto; `p1`: `silence rm` de `c46fabe` reescribe v1 y borra la línea
base).

**P1, cerrados:**
- **P1-1** (proyecto sin revisar y sin aviso cuando el hueco es de contrato): el aviso de 10 min aplica a todo
  hueco `PROJECT`, contrato incluido (§3.4, §6.2), con la prueba
  `test_a_second_project_in_an_already_reported_drift_still_sounds_unreadable`.
- **P1-2** (la reversión limpia degeneraba en emergencia): el runbook de la ola 2 detiene la tarea antes de
  exportar, `export-v1` toma el candado, el destino de la reversión es el merge del PR4 y el cargador del PR4 acepta
  `version` 2. Además, v2 sigue escribiendo `notified_nonstandard` y `last_foto.json` sale del camino al migrar.
  Las variantes (b) y (c) de `--reverse` cubren el caso que la red no veía (§4.4, §8).

**P2: qué se adoptó** (en el texto del plan, con su número de nota):
1. `last_foto.json` se mueve a `respaldos/` al migrar.
2. La regla de sesiones de la línea base reproduce exactamente la de hoy.
3. Sin `state.json` pero con `last_foto.json`, la migración la usa, como hoy (`dispatch.py:1598`).
4. La carga de marcas es tolerante, como hoy.
5. `last_foto.json` en `respaldos/`, y AGENTS.md pasa a decir que el CLI operativo se corre desde producción.
6. Las anclas F1 se migran desde las entradas de `sent_keys`, no desde la foto.
7. Con una línea base `None` se adoptan todos los ids.
8. La suite incluye semillas fijas con corte de migración por `run_tick` (no solo en la herramienta).
9. `kept_ci` incluye los F2b retenidos por coordinador no estándar.
10. `KindSpec.targets` admite varios destinos.
11. El lint de `scope="send"` vive en `ao.py`.
12. Se declaran las diferencias del dry-run. El ensayo en sombra compara solo acciones reales (clave, cid y texto),
    no los nombres de los eventos `dry_run_*`.
15. Un candado que no se puede abrir sigue siendo una excepción visible, no un `busy` silencioso.
16. `execute()` vuelve a mirar marca y cola antes de cada Telegram.
17. Cada PR actualiza las filas de AGENTS.md de los símbolos que mueve. El lint de AGENTS.md pasa a obligatorio
    desde el PR4, no desde el PR10.
18. El redactor entra como herramienta con su lint.
19. Correcciones de texto:
    - `unreadable_since` vive como clave nueva del v1 en el PR2 y pasa al `Ledger` en el PR4;
    - §6.2 lista 9 pruebas;
    - la ruta del plan.
20. Archivos que el plan daba por intactos: `autostart.py` y `run_subprocess`; `parse_quota_resume` en las pruebas;
    `[TIMBRE]` está en 4 módulos.
21. `QueuedAlert` lleva `sticky`. La red incluye saltos de reloj de más de 7 días.
24. Se declara que `checkpoint()` antes de cada Telegram arregla el reenvío con el disco lleno.

**P2: a seguimiento** en el issue #21:
- 13: `activity` ausente → `unknown` → un Telegram por sesión.
- 14b: aviso tras 10 min de `DaemonOffline` mudo. La parte 14a sí se adopta: la relectura sin tope no cuenta para
  `TRANSIENT_ITEM_LIMIT`.
- 22: restos de proyectos borrados de AO; `status=ok` con huecos.
- 23: aviso de saldo perdido si el de cuota sigue en cola.

## 16. Respuesta a la ronda 2 de Fable

Veredicto de la ronda 2: CAMBIOS REQUERIDOS, con P1-1 y P1-2 cerrados y 1 P1 nuevo, ningún P0. Publicado
íntegro en el PR #20. Las sondas `p6` (la foto perdida antes de guardar → 0 avisos pendientes entregados, frente a 2)
y `p7` (la reversión de emergencia ya no duplica) se volvieron a correr y dan sus salidas.

**P1-3, cerrado.** Mover `last_foto.json` volvía destructiva la migración. Ahora:
- hay un orden fijo: copia v1 → escribir v2 → mover la foto, y solo en el primer guardado de un tick real;
- cargar no toca disco, así que un tick que no guarda deja todo como estaba;
- una carga v2 que encuentra la foto la mueve sin leerla;
- la ola 2 detiene la tarea antes del `pull`;
- se corrigió "idempotente" en §6.7;
- hay prueba nueva por `run_tick` y una variante de `--cut-migration` cuyo primer tick no escribe (§4.3, §6.7,
  §8 paso 2).

**P2 de la ronda 2:**
1. **Contradicciones entre el cuerpo y el §15**, corregidas en su sección: §4.3 (sin `state.json` se usa la foto;
   anclas desde la clave), §6.7 (carga tolerante), §6.8 (el candado que no abre da una excepción visible),
   PR2 (9 pruebas; las sesiones de proyectos no procesados se refrescan; `unreadable_since` en v1), PR5 (runbook
   completo), PR10 (lint obligatorio desde el PR4) y §8 (el ensayo compara acciones reales, con una copia nueva por
   corrida). El esqueleto gana `Mark.anchor`, `Mark.extra`, `QueuedAlert.sticky`, `Plan.ci_holds` y
   `keys.unreadable`. Las notas 8, 16, 21 y 24 de la ronda 1 se llevaron a las listas de su PR (PR5, PR8, PR0, PR4).
2. **§3.5 fija qué es "la foto actual"**: todos los ids que listó `session ls`, incluidas las sesiones con hueco.
3. **`kept_ci` se deriva de `KINDS`** (`ci_kept_by`), así que el PR-F2b sí es una fila.
4. **Olas de los PRs nuevos:** B4, B7 y ES en la ola 1; F2b en la ola 3. Quedan fuera del tramo que deshace la
   reversión de la ola 2. `KINDS` entra en el PR3.
5. **Lo que se pierde en un arranque en frío**, ahora con nombre, y evento + Telegram `remigrated_v1` si el código
   nuevo vuelve a encontrar un v1.
6. **El PR de limpieza tiene nombre:** PR11, en la ola 4, con su condición.
7. **Ida y vuelta en la red** (`--reverse` variante d). El PR4 siempre escribe `version: 1`.
8. **Un repo con 200 o más PR** queda con hueco `PRS` sin aviso: a seguimiento en el issue #21.
9. **El canario con pocas marcas:** el ensayo en sombra de Gon-PC es obligatorio antes de la ola 2.

## 17. Ronda 3 de Fable: APROBADO CON NOTAS

Veredicto final: APROBADO CON NOTAS, sin P0 ni P1. Publicado íntegro en el PR #20. Según la política de rondas,
las notas P2 se anotan y el plan se integra. Cada nota se aplica en el PR que toca su parte; quien implemente ese PR
la trata como parte de su encargo.

1. **PR5.** En la regla 1 de §4.3, `cli_contract_error` **sí** guarda cuando avisa o encola la deriva, y ese guardado
   sigue el orden fijo. El ejemplo correcto de tick que no guarda es `busy`, `daemon_offline` o `state_error`. Lo
   protege `test_cli_contract_error_fail_closed_and_deduped_telegram`.
2. **PR5.** Mover la foto, en el paso (c) o en la regla 3, solo lo hace un tick real, nunca un dry-run. Es de mejor
   esfuerzo: si falla (en Windows, por un archivo abierto), queda un evento y se reintenta en la carga siguiente, sin
   tumbar el tick. Con v2 ya escrito, la foto sobrante es inocua.
3. **PR5.** `remigrated_v1` mira `respaldos/last_foto.v1.*`, que solo existe tras una migración completa, y no
   `respaldos/state.v1.*`. Así un corte entre (a) y (b) no da un falso aviso.
4. **PR11.** Un `state.json` con `version: 1` se trata como arranque en frío con el aviso `remigrated_v1`, nunca como
   `state_error`: borrar el archivo sería reenviar todo lo vigente. Antes del `pull` de la ola 4 se comprueba que las
   tres máquinas están en `version: 2`.
5. **PR0 y despliegue.** Para comparar los PR de las olas 2 y 3, la base de la red es el último merge de la ola 1, que
   debe dar una traza idéntica sin máscaras. `c46fabe` queda como base solo para la ola 1.
6. **PR5.** La prueba de P1-3 gana el caso del primer guardado que falla: con `atomic_write_json` fallando, la foto
   sigue en su sitio.
7. **Runbooks (§4.4 y §8).** Un solo patrón: `pgrep -f "[t]imbre tick"`. Con `sh -c`, el patrón sin corchetes
   encuentra al propio shell que lo ejecuta.
8. **PR8.** En el esqueleto, `Outcome` lleva `deferrals` (lo que usa `ci_kept_by`) en lugar de `kept_ci`.
