# Plan: después de la auditoría de Timbre (2 arreglos + limpieza estructural)

Autor: Claude Opus 5.5 (auditoría y plan), 2026-12-06. Fase 0: este PR trae solo este archivo.
Base: `main` en `17a8c65` (la revisión estructural #60–#67 ya integrada y desplegada).
El código va en PRs aparte, uno por bloque, en el orden de la sección 3.

## Cómo leer este plan

La sección 0 dice qué encontró la auditoría y qué se comprobó. La sección 1 fija el proceso y
los modelos. La sección 2 lista las compuertas de cada PR (todas ya existen en `AGENTS.md` o en
la política de David; este plan no agrega compuertas nuevas). La sección 3 detalla los bloques.
La sección 4 es la matriz de fallos por frontera. La sección 5 cubre el despliegue y la sección 6
lo que queda fuera de alcance.

## 0. Qué encontró la auditoría (medido en `17a8c65`)

Cuatro revisores leyeron todo `timbre/`, `tools/` y la forma de `tests/`. Los hallazgos de abajo
se comprobaron en el código; el 0.1 se reprodujo ejecutándolo.

### 0.1 El simulacro no decide igual que el tick real (regla B4)

Con dos avisos de un mismo proyecto que escala, `run_tick` real da
`['escalated_unresponsive', 'suppressed_silenced']`, y con `TickConfig(dry_run=True)` da
`['dry_run_escalated_unresponsive', 'dry_run_escalated_unresponsive']`. Causa:
`timbre/delivery.py` (`_Delivery.notices`) pregunta `self.outlet.silenced(pid)` para saber si el
proyecto ya escaló en este tick. `RealOutlet.silence` escribe el store, pero `_Channel.silence`
del outlet de ensayo no hace nada. Al aviso de cuota de un proyecto silenciado le pasa lo mismo:
solo `RealOutlet.notify_quota` lo descarta (evento `quota_notice_silenced`), y ninguna prueba lo
cubre. Contradice la Frontera 3, punto 4, de `docs/plans/2026-12-06-revision-estructural/plan.md`.

Reproducción (escenario de `tests/test_timbre_dispatch.py::TestDispatchFlows::test_one_escalation_per_project_per_tick`):
`unanswered_streak={"proj-a": 2}`, un coordinador idle `orch-a` y dos trabajadores idle `w-1` y `w-2`,
tick a las 10:10Z, los dos modos.

### 0.2 «El saldo gana a todo» no se cumple dentro de un tick

`timbre/quota.py::_blocking_stop` recorre los fallos activos del más nuevo al más viejo y
devuelve el primero que sea `BALANCE` o `QUOTA_WITH_TIME`. Su comentario dice «Money outranks
everything». Con un saldo agotado más viejo y una cuota con hora más nueva vistos en el mismo tick,
la espera queda `quota_with_time` y el aviso promete una hora cuando en realidad hay que recargar.
La prioridad correcta ya existe en `_KIND_RANK` y `supersedes`, pero solo se aplica entre ticks.

### 0.3 Complejidad que sobra

- Lo que conserva el aviso de CI pendiente (`ci_kept_by`, `keeps_edge_on`, `_EDGE_KEPT_ALWAYS`,
  el enum `Deferral`) siempre responde «sí» con cualquier entrada posible, y
  `Deferral.NO_LIVE_ORCH` no se construye nunca.
- `TickEnv` lee `config.dry_run` 8 veces aparte de la división entre outlets; el outlet tiene
  `Meta`, `say_once`, un `RealOutlet.notify_david` idéntico a `notify_once`, y la verificación
  «ya entregado o en cola» copiada en 7 sitios.
- Seis reglas por tipo de hecho viven fuera de `KINDS` (comparaciones `== "F…"`); hay columnas
  de `KindSpec` que nadie lee.
- `rules.py`, `autostart.py` y `cli.py` repiten la misma lógica por pares.
- `transcripts.py` deja la ventana del transcript a medio parsear; hay dos `AoClient` por tick.
- Código muerto: `Ledger.covered_spell`, `Marks.covered_spell`, `pending_cut_keys`,
  `keys.parse_f1`, `GapScope.PRS` (no lo produce nadie en producción), 35 de los 59 nombres de
  `timbre/__init__.py`.
- Las pruebas usan 5 dobles de AO distintos (la migración a `AoWorld` quedó a medias) y 14
  archivos comparten una cabecera de ~55 líneas copiada.

## 1. Proceso y modelos

- Es un cambio con riesgo (toca entrega, estado y cuota, y cruza módulos): este PR de plan va
  primero y el código después, con el coordinador AO del proyecto.
- **Coordinador:** `agy` con `gemini-4-neon-high`.
- **Implementa:** `opencode-v2` con `opencode-go/deepseek-v4.1-flash`.
- **Revisor de cada PR de código:** `claude-code` con `opus`. `ai-review` es informativo.
- **Revisor de este plan:** `agy` con `gemini-4-neon-high` en una sesión de revisión propia. El
  plan lo escribió Opus, y la política pide un modelo fuerte distinto del autor.
- **Relevo tras la ronda 3 con un P0/P1 real:** `agy` con `gemini-4-neon-high`, contexto limpio,
  tope de 2 rondas, `principle-attack-the-premise`.
- **Auditoría del conjunto antes de desplegar:** `claude-code` con `opus`, en una sesión nueva,
  sobre todo `17a8c65..HEAD`.
- No se usa Fable.

## 2. Compuertas de cada PR

Ninguna es nueva: todas vienen de `AGENTS.md`, de las reglas del trabajador o de la política de
David.

1. `python -m unittest discover -s tests -q` en verde, local y en CI.
2. `python3 tools/replay_diff.py --base <commit del que parte el PR> --seeds 500 --state-bytes`
   con 0 diferencias en los bloques 0-diff (PR3–PR9). `--state-bytes` no consulta
   `declared_difference` y sale con código 1 ante cualquier diferencia de traza o de `state.json`,
   así que en PR1 y PR2, los únicos que cambian comportamiento a propósito, se corre la misma orden
   sin `--state-bytes` (PR2 además cambia la espera guardada de `quota_with_time` a `balance`).
   Cada uno declara su diferencia con una prueba en `tools/replay_proofs.py`, como hoy
   `dry_run_after_wake`, nunca como máscara.
3. Ningún archivo pasa de 1000 líneas. Los más cerca hoy son `tests/test_timbre.py` (942),
   `tests/test_rules.py` (940) y `tests/test_architecture_boundaries.py` (937): las pruebas
   nuevas van en archivos propios.
4. Cuando un PR cambia una regla de `AGENTS.md` §Rules and what enforces them, actualiza su
   fila; las citas que dejen de existir se corrigen en el mismo PR (`TestAgentsMdCitations`).
5. En PR1 y PR2, la salida real de la prueba nueva fallando en la base y pasando en la rama.
6. El PR dice las líneas de código antes y después (`python3 tools/medir_codigo.py timbre/*.py`).

## 3. Bloques, en orden

### Ola A: los dos arreglos

**PR1 `timbre/aud-01-ensayo-b4`: el ensayo decide igual que el real.**
- Prueba nueva `tests/test_dry_matches_real.py` por `run_tick`: el escenario de 0.1 en real y en
  ensayo da las mismas decisiones en orden (evento sin el prefijo `dry_run_`, `project_id`,
  `fact_key`). Segundo caso: el aviso de cuota de un proyecto silenciado se suprime en los dos modos.
- Arreglo: `_Delivery` lleva `escalated: set[str]` (como ya lleva `streak_incremented`); B4
  pregunta eso más los silencios del inicio del tick, no al outlet. La supresión de la cuota por
  silencio se decide en `decide` (una nota `suppressed`, como `UnreadableNote`); el outlet solo
  hace el envío o lo anuncia. Al mover esa supresión, `_Delivery.quota()` conserva para la nota
  suprimida el `checkpoint()` + `ack_notice(...)` que hoy ejecuta `RealOutlet.notify_quota`: sin
  ese ack la espera queda con `notice_pending=True` y el aviso se reintenta. Si alguna semilla
  dispara la cuota silenciada en ensayo, se cubre en `tools/replay_proofs.py` con su prueba, como
  la de B4.
- Diferencia declarada: las semillas de ensayo con B4, con su prueba `b4_dry` en
  `tools/replay_proofs.py`.

**PR2 `timbre/aud-02-saldo-gana`: el saldo gana dentro del mismo tick.**
- Prueba nueva `tests/test_timbre_balance_priority.py` por `run_tick`: saldo agotado más viejo y
  cuota con hora más nueva en el mismo tick dan una espera `balance`, un aviso que pide recarga
  sin hora y la cadencia de 30 min.
- Arreglo: `_quota_timeline` clasifica una sola vez y devuelve
  `_Failure(at, session, turn, stop: ProviderStop)` con `stop` obligatorio; `_blocking_stop` es
  `max(active, key=lambda f: (_KIND_RANK[f.stop.kind], f.at, f.turn.id))`. El `turn.id` final
  conserva el desempate de hoy: `active` viene ordenada por `(finished_at, turn.id)` y
  `reversed(active)` prefiere el `turn.id` mayor cuando `completed_at` empata, que es lo que hace
  el `max` con la misma cola. Se borran las ramas `stop is None` y `stop_session or session` que
  esa invariante vuelve imposibles, y el parámetro `failed_at` de
  `classify_provider_stop`/`_parse_resume`, que solo usan las pruebas.
- Junto: `QuotaBook` congelado, sin `put`/`remove`/`items`/`__len__`/`__contains__`, que
  producción no usa; las pruebas pasan tuplas y se borra `QuotaWait.__post_init__`.

### Ola B: limpieza sin cambio de comportamiento (0 diferencias en la red de reproducción)

**PR3 `timbre/aud-03-ci-no-entregado`: se conserva lo que no se entregó.**
- `Plan` conserva `held_ci` (los bordes `(project_id, pr)` que el detector retuvo) y los pares
  `(edge, fact_key)` de los hechos de CI del tick: `held_events` sigue emitiendo `held_ci_done`
  desde ahí, y `Baseline.advance` recibe `kept_ci = held_ci ∪ {ci_edge(h) de los hechos de CI de
  este tick cuyo fact_key no se entregó}`, como ya hacen F7 y F9.
- Se borran `ci_kept_by`, `keeps_edge_on`, `_EDGE_KEPT_ALWAYS`, `Deferral`, `ci_edges` de las 5
  acciones de `plan.py`, `_Delivery.defer` y sus llamadas, `Retention.ci_kept` y `Outcome.kept_ci`.
- `tests/test_kinds.py` (`test_ci_kept_by_reads_the_f2b_row_and_nothing_else`,
  `test_f2b_keeps_its_edge_like_f9_and_f7`) se reescribe sobre el comportamiento: un F2b no
  entregado vuelve a sonar tras un silencio, una cuota, un coordinador ocupado, un error de envío y
  una escalada. `tests/test_tick.py::TestAF2bSurvivesASilence` queda sin tocar y en verde.

**PR4 `timbre/aud-04-modo-unico`: el ensayo vive en un solo objeto.**
- Un objeto de modo (real o ensayo), elegido una vez en `TickEnv.build`, es dueño del lock, del
  destino de eventos, del marcador, de la caché del repo y de lo que guarda `finish`. `run()` pasa
  `ledger`/`foto`/`outlet` como locales; se van los `Optional` de `TickEnv` y el `captured_at`
  duplicado. `_contract_error` deja de duplicar el filtro a mano, pero conserva la semántica: en
  real mira `delivered` y `queued` antes de `ledger.prune(self.now_dt)` y usa `notify_once`; en
  ensayo usa `notify_david`, que anuncia sin consultar la cola (seed-009 tick 12: el F4 ya está en
  la cola y aun así se anuncia). Al consolidar el outlet, esa semántica de `notify_david` en seco
  se mantiene.
- Outlet: se borran `Meta`, `say_once`, `RealOutlet.notify_david` y el despacho por texto de
  `DryOutlet.notify`; la verificación «ya entregado o en cola» queda en un `Ledger.already_said(key)`;
  `tel` entra por el constructor de `RealOutlet`.
- Se borran `Outcome.sent_count` (solo lo lee una prueba), el `config` sin uso de `execute` y el
  `checkpoint()` final de `RealOutlet.escalate`. `QuotaStep.entered: frozenset[str]` reemplaza los
  dos escaneos de `event.name == "quota_wait_enter"`. `RetryContext` recibe la `View`, que se
  mueve a `plan.py`.
- Si el diff queda grande, el implementador puede partirlo en 4a (modo) y 4b (outlet).

**PR5 `timbre/aud-05-kinds-completo`: lo que es por tipo vive en `KINDS`.**
- Las 6 reglas sueltas pasan a columnas de `KindSpec`, o se borra la columna que no gobierna nada:
  la excepción de cuota para F4 (`decide.py`), F8 cubierto, las anclas de F9, el corte repetido
  (`detector.py`), F7 en `remember_cuts` (`baseline.py`) y `PHASE_BY_KIND` de F5 (`ledger.py`).
  `KindSpec` recibe valores por defecto y desaparece `_level`.
- `tests/test_architecture.py::TestOneSourcePerKind` crece para encontrar `kind == "F…"` fuera de
  `models.py`: es la prueba con la que `AGENTS.md` ya hace cumplir «one row of `KINDS`», no una regla
  nueva.
- Detector: los cortes recordados se calculan antes de las reglas y marcan `flagged` (se va el
  filtro posterior de F1); `closure` pasa a `_Project`; `_remembered_cuts` usa `_fact`;
  `TurnSnapshot.ended_at` reemplaza las 7 copias de `completed_at or started_at`;
  `_notices_for` calcula la acción principal una vez.

**PR6 `timbre/aud-06-lectura`: un cliente y una ventana.**
- `read_foto(client: AoClient, …)`: un solo `AoClient` por tick; se van `runner`/`ao_bin`/
  `ao_timeout` del lector y `DEFAULT_AO_TIMEOUT`. La comprobación del binario `ao` ausente
  (`resolve_ao_binary()` vacío → `DaemonOffline("ao binary not found")`) queda en tiempo de
  lectura, no en `TickEnv.build`: un helper compartido (o `read_foto`/`AoClient` al leer) lo
  devuelve y lo llaman `TickEnv.read()`, `_handle_read`, `_handle_detect` y
  `rules._fetch_project_rules`. `TickEnv.build` sigue construyendo su `AoClient` (binario resuelto
  o `"ao"` de respaldo), así `early()`/`outlet_for()` tienen `self.ao.ao_bin` y el orden
  `lock()`/`load()`/`early()` no cambia; `detect --state-dir --foto` sigue funcionando sin `ao`
  (build va antes del `--foto` en `cli.py:228/244`). `default_provider` usa
  `self.read(PROJECT_GET_CMD, …, counted=False)` dentro del mismo `try/except LockViolationError`
  de hoy: una base bloqueada deja la cuenta sin nombre, nunca para el tick. Un
  `read_ready_status(client)` compartido con `rules.py`. Se borra `AoClient.contract`.
- `transcripts.py`: `_parse_window` parsea los turnos en la frontera (sin `has_turns`,
  `turns_shape_error`, `payload_error`) y `_read_transcript` es un solo flujo.
- Se borra `GapScope.PRS`; `failed_gh_repos` queda como única fuente y
  `Foto.pr_unreadable_projects` como única política. Se borra `_gap_projects` del lector.

**PR7 `timbre/aud-07-tablas-cli`: los pares, escritos una vez.**
- `rules.py`: tabla orchestrator/agent y un `_plan(project)` compartido por `check` y `sync`.
- `autostart.py`: `AutostartPlan` tipado con `plan_install`/`plan_uninstall` y un `apply`. La
  salida JSON de `autostart install --json` queda idéntica: el despliegue la usa.
- `cli.py`: `_Cmd.run(ctx)`, `_EXIT_BY_STATUS`, `_detector_config(args)` y un `StateDir` en
  `store.py` con las rutas y `lock()`; `silence add` va junto a `unsilence_project`.
- `guard.py`: validadores por `get_args(CommandScope)`; se borran los alias
  `MESSAGE_PREFIX`/`MAX_MESSAGE_LEN` y la doble validación de `run_guarded`.

### Ola C: muerto y pruebas

**PR8 `timbre/aud-08-muerto`:** se borran `Ledger.covered_spell`, `Marks.covered_spell`,
`pending_cut_keys`, `keys.parse_f1`, `mark_nonstandard_notified`, `format_timbre_message` y la
vuelta `parse_f9` de `absorb_anchors`; `timbre/__init__.py` recorta `__all__` a lo que alguien
importa; `tools/replay_diff.py` pierde los reexports sin uso y su `main` usa un `SeedRun` con una
función por modo.

**PR9 `timbre/aud-09-pruebas` (se puede partir en 2):** se termina la migración a
`tests/support/ao_world.py::AoWorld` y se borran los otros dobles; imports explícitos en lugar
de la cabecera copiada; un solo `_utc`. Ninguna aserción se relaja: se mueven con sus valores.

## 4. Matriz de fallos por frontera

### Frontera 1: lecturas de AO y `gh` (PR6)
1. **Nivel:** por proyecto y por tick, como hoy. Lo que no se lee deja el proyecto sin leer
   (`ReadGap`); solo AO caído, una lectura global o el `TRANSIENT_ITEM_LIMIT`-ésimo transitorio
   paran el tick. PR6 junta el presupuesto de transitorios en un solo `AoClient`; hoy está partido
   entre el del tick y el del lector.
2. **Timeout, 429/5xx, base bloqueada:** TRANSIENT por `classify`, nunca contrato roto.
   **401/403** en una lectura global: AO caído, no se marca nada como perdido. **Respuesta vacía o
   incompleta:** brecha del proyecto o contrato roto según `shape_error`, igual que hoy.
3. **Pieza apagada:** AO apagado da `daemon_offline`; si falta el binario `ao` sigue dando
   `DaemonOffline("ao binary not found")` en tiempo de lectura (helper compartido o `read_foto`/
   `AoClient` al leer, llamado por `TickEnv.read()`, `_handle_read`, `_handle_detect` y
   `rules._fetch_project_rules`), no en `TickEnv.build`; `gh` que falla deja los PRs de ese repo
   ilegibles por `failed_gh_repos` (única fuente tras borrar `GapScope.PRS`).
4. **Reinicio a mitad:** la lectura no escribe nada salvo la caché del repo, por
   `atomic_write_json`; nada queda atorado.
5. **Pruebas:** `tests/test_ao_client.py::TestOneClassification`, `tests/test_tick_isolation.py`,
   `tests/test_lector.py::TestTheGhPrListLimit`, `tests/test_timbre_state_cli.py` y la red de
   reproducción con 0 diferencias.

### Frontera 2: escalada, silencio y aviso de cuota (PR1, PR4)
1. **Nivel:** por proyecto y por tick: una escalada por proyecto (B4); el silencio vale desde que
   se escribe.
2. **Error de envío** (`ao send` con timeout o 5xx): el hecho no se entrega y espera al tick
   siguiente, como hoy. 401/403 de `ao send`: igual que un error de envío; no se marca entregado.
3. **Coordinador vivo ausente u ocupado:** se aplaza (`DeferAction`), sin escalar dos veces.
   **Proyecto silenciado:** el aviso de cuota se suprime en real y en ensayo, y la supresión
   conserva el `ack_notice` (sin dejar `notice_pending=True`), como hoy `RealOutlet.notify_quota`.
4. **Cambio de modo:** real y ensayo dan las mismas decisiones; el ensayo no escribe
   `silence.json`, `state.json` ni `events.jsonl`. **Reinicio entre la escalada y el resto de los
   avisos:** el silencio ya está en disco y el tick siguiente los retiene como silenciados.
5. **Pruebas:** `tests/test_dry_matches_real.py` (nueva, por `run_tick`),
   `tests/test_timbre_dispatch.py::TestDispatchFlows::test_one_escalation_per_project_per_tick`,
   `tests/test_cli.py::TestDetectReproducesAnEscalation`, y, si alguna semilla dispara la cuota
   silenciada en ensayo, su prueba en `tools/replay_proofs.py`.

### Frontera 3: aviso de CI pendiente y línea base (PR3)
1. **Nivel:** por PR y cabeza (`ci_edge`), por tick.
2. **Error de envío:** el F2b no se entrega, su borde se conserva y vuelve a sonar.
3. **Coordinador ocupado, proyecto silenciado, en cuota o escalado:** no entregado, se conserva.
   Es la misma regla que hoy, ahora escrita una sola vez.
4. **Reinicio entre la entrega y el guardado:** la clave entregada ya está en las marcas, así que
   no se repite; lo no entregado vuelve a sonar una vez. **Ensayo:** la línea base en memoria puede
   diferir, pero nunca se guarda.
5. **Pruebas:** `tests/test_tick.py::TestAF2bSurvivesASilence` (sin tocar), las pruebas
   reescritas de `tests/test_kinds.py` y la red de reproducción con `--state-bytes`.

### Frontera 4: máquina de cuota (PR2)
1. **Nivel:** por proyecto, sobre los fallos activos de todas sus sesiones (hasta un turno sano).
2. **Sin lecturas nuevas:** clasifica el texto del error que ya trae la Foto. Un error que no se
   reconoce no entra a la línea de tiempo, igual que hoy.
3. **`default_provider` ilegible:** el aviso de saldo no nombra cuenta por defecto, como hoy.
4. **Reinicio:** la espera nueva y su reinicio de atención se escriben juntos (`quota` en
   `delivery.py`). Una espera de saldo nunca baja a cuota (`supersedes`). Un tick cortado entre dos
   avisos de entrada manda el que falta una sola vez.
5. **Pruebas:** `tests/test_timbre_balance_priority.py` (nueva, por `run_tick`),
   `tests/test_timbre_balance.py::TestBalanceIsNotQuota`,
   `tests/test_quota_notices.py::TestTwoEntryNoticesAcrossACrash`.

### Frontera 5: estado en disco y modo del tick (PR4, PR7)
1. **Nivel:** por directorio de estado; un tick a la vez por `OsLock`.
2. **`state.json` o `silence.json` corrupto:** `state_error` sin escribir; un `state.json` v1 sigue
   siendo un arranque en frío con un solo aviso `remigrated_v1`.
3. **Lock tomado:** `busy`; un lock que no se abre lanza error, no `busy`.
4. **Reinicio a mitad:** todas las escrituras van por `atomic_write_json`/`atomic_write_text`;
   `silence rm` sigue guardando `state.json` antes que `silence.json`. El objeto de modo no cambia
   ese orden. En ensayo `notify_david` no consulta la cola y no escribe nada; en real
   `_contract_error` conserva `delivered`/`queued` antes de `ledger.prune(self.now_dt)`.
5. **Pruebas:** `tests/test_ledger_migration.py::TestTheV1StateOnDisk`, `tests/test_store.py::TestOsLock`,
   `tests/test_architecture_boundaries.py::TestStateWritesHaveOneHome`,
   `tests/test_architecture_boundaries.py::TestDryRunIsDecidedInOnePlace`.

## 5. Auditoría del conjunto y despliegue

1. Con PR1–PR9 integrados: auditoría de `17a8c65..HEAD` por `claude-code` `opus` en una sesión
   nueva, con la política de rondas para sus P0/P1. La red de reproducción va en dos tramos:
   `python3 tools/replay_diff.py --base 17a8c65 --seeds 500` (sin `--state-bytes`, para que
   `declared_difference` explique solo las diferencias de PR1 y PR2) y, sobre la parte 0-diff
   (desde la cabeza de PR2 hasta `HEAD`), `python3 tools/replay_diff.py --base <cabeza de PR2>
   --seeds 500 --state-bytes` con 0 diferencias. `--state-bytes` no consulta
   `declared_difference` y falla ante cualquier diferencia, por eso no se usa sobre el rango que
   incluye PR1/PR2.
2. Despliegue sin esperas en las tres máquinas, una tras otra, como dice `AGENTS.md` («Where the
   tick runs»): `git -C <producción> fetch origin && git -C <producción> pull --ff-only`, ensayo
   `timbre tick --dry-run --json` desde producción, y dos ticks con `status=ok` y `commit=<HEAD>`.
   Si una comprobación falla, se revierte esa máquina y se detiene.
3. Reversión: ningún bloque cambia el formato guardado ni las claves, así que basta `git revert`
   y repetir el despliegue.

## 6. Fuera de alcance (P2)

- Un verificador de tipos en el CI (pyright o mypy): sería una compuerta nueva; queda como
  sugerencia en un issue. Se arreglan solo los defectos de contrato que la auditoría vio, como
  `PrSnapshot` sin importar en `timbre/lector.py`.
- Guardar `QueuedAlert.sticky` en `state.json`: cambiaría el formato guardado; hoy se deduce del
  `kind` al cargar y funciona.
- Las cabeceras repetidas de `texts.py` y `_action_target` de `report_text.py`: cambiar textos
  mueve longitudes que deciden dónde se parten los avisos.
- Tipos de hecho, umbrales o reglas nuevas; formato de claves y CIDs (`keys.py`, `codec.py`).
