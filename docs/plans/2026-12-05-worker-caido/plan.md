# Plan: Timbre despierta al coordinador en minutos cuando un trabajador se cae

Autor: GLM-5.4 (implementador), 2026-12-05. Fase 0 del encargo
del coordinador, `timbre-caida-01`. Este PR trae solo este archivo.
Base: `main` en `89d65b0`. El código va en otro PR, desde la rama `timbre/f10-worker-caido`.

## Cómo leer este plan

Las secciones 0 a 2 deciden y justifican. La sección 3 es la matriz de fallos que pide
`rules/orchestrator.md` §Compuerta de plan. La sección 4 es la lista de trabajo del PR de
código, con la evidencia que marca cada casillero. La sección 5 dice cuándo el PR de código
se puede entregar. Los apéndices guardan la evidencia, lo que se descartó y lo que queda
pendiente.

Las pruebas solas no alcanzan como verificación de un cambio con riesgo. Este plan se verifica
en tres planos. Unidad: la suite completa en verde. Real: la prueba del caso real por
`run_tick`, que falla en `main` y pasa en la rama, más la red de reproducción de 500 semillas.
Coste: el tick no hace ninguna lectura nueva a AO.

**Compuerta de revisión.** Ninguna. El PR de código no cambia ninguna interacción de usuario.

## 0. Punto de partida, medido

### 0.1 Líneas de código antes y después

`C:\Python314\python.exe tools/medir_codigo.py timbre/*.py` sobre `89d65b0`:

```text
total 11181 | código 8742 | docs+comentarios 933 | en blanco 1506
```

Este PR no toca código ni pruebas. Antes y después son la misma tabla.

### 0.2 El caso real, leído en AO

Las dos lecturas de solo lectura que autoriza el encargo, más una tercera de la misma sesión
para ver cómo terminó. Todas con AO 0.15.8, el 2026-12-05.

```text
ao session get proj-caso-26 --transcript 10 --before 359 --json
ao session get proj-caso-1 --transcript 10 --before 425 --json
ao session get proj-caso-26 --transcript 10 --before 365 --json
```

| Hora (UTC) | Dónde | Qué se ve |
| --- | --- | --- |
| 11:03:21Z | trabajador `-26`, entrada 355 | actividad `ao_action` sin turno. |
| 11:16:15Z | trabajador `-26`, entradas 356 y 357 | dos mensajes `role: user`, `origin: automation`. Son los comentarios de la revisión. La 356 abre el turno `03be62…`. La 357 pide el turno `b46752…`, que nunca arranca. |
| 11:16:21Z | trabajador `-26`, entrada 358 | actividad `reasoning` del turno `03be62…`. Es su última entrada. |
| 11:16:21Z a 11:16:39Z | coordinador `-1`, turno `f7ed3a…` | mensaje de automatización, respuesta del asistente, comando, razonamiento. Después no tiene ningún turno hasta las 13:18:12Z. |
| 11:17:27Z | trabajador `-26` | el turno `03be62…` pasa a `failed` con `Internal error: OpenCode server is unavailable` y `providerData.errorName: ServerUnavailable`. |
| 13:18:01Z | `events.jsonl` | suena `F5_stalled_2h`. Dato del encargo. No lo comprobé, porque el estado vivo está prohibido para este trabajador. |
| 13:18:12Z | coordinador `-1`, turno `bf637c…` | el coordinador reacciona. |
| 13:18:52Z | trabajador `-26` | una entrada `user/automation` (359) abre el turno `b781f8…`. En el mismo instante el turno en cola `b46752…` pasa a `failed` con `controller ended before the turn completed`. |
| 13:19:52Z | trabajador `-26` | el turno `b781f8…` termina `completed`, con dos mensajes del asistente (361 y 364). |

La firma del caso es esta. El último turno del trabajador falló. Su ventana muestra la
petición (356) y una actividad de razonamiento (358), y ningún mensaje del asistente. El
trabajador quedó `idle`, vivo y sin turno abierto. Timbre habría podido verlo en cualquier
tick a partir de las 11:17:27Z.

### 0.3 Por qué no sonó nada, confirmado en el código

- `_f1` (`timbre/detector.py`, líneas 383 a 409) exige `last_activity_at` mayor que la del
  coordinador. La última actividad del trabajador (11:16:21Z) es anterior a la del
  coordinador (11:16:39Z). F1 calla por diseño.
- `_f6` (líneas 319 a 358) exige `_is_working` (líneas 58 a 68). Esa función pide `active` o
  un turno abierto. El trabajador quedó `idle` sin turno abierto.
- `_cut_turn` (líneas 115 a 140) solo acepta turnos `failed` cuyo error trae un marcador de
  `_CUT_TURN_MARKERS` (líneas 42 a 47). El error del caso no trae ninguno.
- `_f5` espera `project_stalled_seconds`, que son 7200.

### 0.4 Lo que la evidencia agregó y el encargo no decía

1. Hubo un segundo turno fallido. `b46752…` se pidió en el mismo instante que `03be62…`, no
   tiene `startedAt` ni `providerTurnId`, y recién falló a las 13:18:52Z. Falló cuando el
   coordinador reanudó al trabajador y AO reemplazó su controlador. Ese texto,
   `controller ended before the turn completed`, también aparece al reanudar un harness
   muerto. Por eso este plan no excluye ningún turno por el texto de su error.
2. El trabajador ya no está caído. Su último turno es `b781f8…`, `completed` y con respuesta.
   Con la regla de la sección 2.2, F10 hoy no sonaría para esa sesión.
3. No quedó capturado el ítem de `ao session ls` del trabajador a las 11:19Z. El encargo
   afirma que no hubo ningún F1, así que su `lastActivityAt` no superaba el del coordinador.
   La fixture de la sección 4 usa `idle` con `lastActivityAt` a las 11:16:21Z, y una segunda
   prueba usa las 11:17:27Z para cubrir la otra geometría.

### 0.5 Mediciones de solo lectura

Ninguna escribió en el estado vivo ni en las carpetas de producción. Los scripts van en el
apéndice A.

**A. Trabajadores vivos hoy** (`read_foto` sin caché, 16:56Z, AO 0.15.8).

| Qué | Valor |
| --- | --- |
| proyectos, sesiones, trabajadores | 6, 199, 145 |
| trabajadores vivos (no terminados) | 31 |
| vivos y sin mergear | 5 (2 con último turno terminado, 3 con el primero en curso) |
| de esos, con último turno `failed` | 0 |
| de esos, con último turno `completed` sin mensaje del asistente | 0 de 2 |

F10 habría sonado cero veces al desplegarse con los datos de hoy.

**B. Forma de los turnos** (145 transcripts, ventana 60, tope 400).

| Clase de turno terminado | Trae su petición | Trae mensaje del asistente | Turnos |
| --- | --- | --- | --- |
| `completed` | no | sí | 5 |
| `completed` | sí | sí | 346 |
| `failed`, corte de AO (dominio de F7) | sí | sí | 4 |
| `failed`, error interno (el caso real) | sí | **no** | 1 |
| `failed`, `controller ended…` | sí | no | 5 |
| `failed`, `controller ended…` | sí | sí | 9 |
| `failed`, `request cancelled` | sí | sí | 8 |

Otros estados vistos: `running` 4, `interrupted` 3, `queued` 1. `recovered`, cero. Ninguna
entrada sin `createdAt` en las 145 ventanas. Los 3710 mensajes del asistente son todos
`kind: message` con `origin: provider`.

`interrupted` es un estado que AO 0.15.8 emite y que `TurnState` no conoce. Hoy degrada a
«turno desconocido» y no tumba el tick. Queda anotado en la sección 6.

**C. Red de reproducción.** El generador (`tests/replay/scenarios.py`, líneas 34 y 292 a 298)
ya tiene el evento `ev_other_failure`, que deja a un trabajador vivo con su último turno
`failed` por `tool call failed: exit status 2`. No es corte ni cuota.

| Qué | Valor |
| --- | --- |
| semillas de 500 con ese evento | 49 (9.8 %) |
| con una regla «falló y ya» aplicada solo en memoria, semillas que cambian | 37 (12 idénticas) |
| de esas, con envío real de F10 | 22 (de 1 a 3 envíos) |
| de esas, solo cambia `hechos` o el ensayo en seco | 15 |
| con una escalada en otro tick que en la base | 2 (semillas 251 y 396) |
| con recuperaciones distintas | 4 (semillas 213, 372, 394 y 471) |
| envíos añadidos que no son F10 | 0 |
| semillas doradas afectadas de 60 | 6 (3, 5, 15, 43, 45 y 147) |

En todas las semillas el único envío nuevo es el aviso F10. El problema está en la
consecuencia. Cada aviso cuenta para la racha de avisos sin respuesta, así que puede
adelantar una escalada, y consume un resultado de `send_outcomes`, así que cambia qué envío
falla y cuál se recupera. Esas cascadas no se pueden probar tick por tick de forma mecánica
con el diseño actual de `declared_difference`. La sección 2.4 dice cómo las evita este plan.

## 1. Meta, alcance y premisas

**Meta.** Que Timbre despierte al coordinador en el primer tick que cumpla 120 segundos desde
el fin del último turno de un trabajador vivo que terminó sin respuesta propia, aunque el
coordinador haya tenido actividad después. Un aviso por episodio, con llave estable, como F6
y F7.

**Fuera del alcance de la primera versión.** Todo lo de la sección 6.

**Premisas que este plan no pudo comprobar.**

1. Que `events.jsonl` no tuvo ningún evento del proyecto entre las 11:17Z y las 13:18Z. Lo
   dice el encargo. El código de la sección 0.3 lo explica.
2. El estado exacto del turno `b46752…` entre las 11:16:15Z y las 13:18:52Z. Sin `startedAt`
   ni `providerTurnId`, lo más probable es `queued`. La primera versión no depende de ello.

## 2. Decisiones

### 2.1 (a) Hecho nuevo `F10_worker_dead`, no una extensión de F7

| | `F7_turn_cut` | `F10_worker_dead` |
| --- | --- | --- |
| Qué dice | AO cortó el turno por silencio. | El último turno del trabajador terminó sin su respuesta. |
| Dónde se busca | En todos los turnos fallidos de la ventana. | Solo en el último turno terminado. |
| Con sucesor en curso | Sigue sonando. | No suena. Alguien reanudó al trabajador. |
| Caducidad | 900 s (`cut_turn_fresh_seconds`). | Ninguna. El episodio termina cuando hay un turno más nuevo. |
| Memoria | Borde `baseline_cut` y memo (`Baseline.cuts`, `_remembered_cuts`, `cut_expired`). | Ninguna. Es un hecho de nivel, como F1 y F6. |
| Criterios | Uno, por texto del error. | Dos. Fallido sin respuesta, y completado sin respuesta. El segundo no es un corte. Además, un reporte propio posterior descarta F10: tras la petición en `completed`, tras el fin del turno en `failed` (2.5). |
| Qué hace el coordinador | Revisar qué alcanzó a hacer lo que se colgó. | Retomar un trabajador que no va a seguir solo. |

Extender F7 obligaría a guardar cortes que no son cortes dentro de `baseline.cuts`, a cambiar
el significado de un estado que la red de reproducción protege, y a escribir dos textos bajo
una misma etiqueta. Comparten lo que les corresponde. Un aviso por episodio, llave por id de
turno, hablan por el F1 del trabajador; el F8 sigue siendo su propio aviso y un reporte propio
posterior descarta F10 (2.5).

### 2.2 (b) Criterio exacto y cómo lo extrae `transcripts.py`

**Definiciones.** Para un turno terminado `T`:

- Petición de `T`: entrada con `turnId` igual al id de `T` que es entrada de modelo, es decir
  `role: user` u `origin` en `human` o `automation`. Es el `_is_model_input` que ya existe.
- Respuesta de `T`: entrada con `turnId` igual al id de `T` y `role: assistant`.
- Las actividades (`reasoning`, `command`, `ao_action`) no son respuestas. En el caso real hay
  una después de la petición y el turno sigue muerto.

**Nuevo campo `last_turn_reply`**, con tres valores.

| Valor | Cuándo |
| --- | --- |
| `unanswered` | La ventana trae una petición de `T` y no hay respuesta de `T`, o la última respuesta es anterior a la última petición. |
| `answered` | Hay una respuesta de `T` posterior a la última petición. |
| `unknown` | La ventana no trae ninguna petición de `T`, alguna entrada de `T` no se puede fechar, `entries` no es legible, el orden no es `oldest_first`, o no hay último turno. |

El orden es por `createdAt`. Si empata, por posición en la ventana. Ante duda, `unknown`, y
`unknown` nunca produce un aviso.

**Regla F10.** Suena cuando se cumplen todas, para un trabajador de un proyecto con
coordinador vivo:

1. Es `worker`, no está terminado y su `status` no es `merged`.
2. Su `activity` es `idle` y no tiene turno abierto.
3. Su `last_turn` existe y su estado es `failed` o `completed`.
4. `last_turn_reply` es `unanswered`.
5. Si el turno es `failed`, su error no es un corte (`is_cut_turn_error` da falso) ni una
   parada de proveedor (`is_quota_error` da falso).
6. `captured_at` menos el fin del turno (`completed_at`, o `started_at` si falta) es de 120
   segundos o más. Es `worker_idle_seconds`, el mismo umbral de F1.
7. `foto.reports_error` es `None` y ningún reporte de `foto.pending_reports` de esa sesión
   descarta el aviso, lo haya visto ya el coordinador o no. El corte depende del estado del
   turno:
   - turno `completed`: descarta cualquier reporte con `created_at >= last_turn_asked_at`;
   - turno `failed`: solo descarta un reporte con `created_at >= ended_at`, donde
     `ended_at = last_turn.completed_at or last_turn.started_at`; si `completed_at` es `None`,
     `ended_at` es `started_at`, el mismo respaldo que ya usa la edad de 120 s. Un reporte
     escrito mientras el turno aún corría no prueba que el trabajador sobreviviera al fallo
     (2.5).

**Por qué «fallido y sin respuesta» y no solo «fallido».** El encargo permite las dos
lecturas. Los datos de la tabla B las separan.

| Regla | Turnos en los que suena (de la tabla B) | De ellos, muertes reales |
| --- | --- | --- |
| Fallido, sin corte ni cuota | 23 | 1. Los otros 22 son detenciones deliberadas. |
| Fallido y sin respuesta, sin corte ni cuota | 6 | 1, más 5 `controller ended` sin respuesta. |
| Completado y sin respuesta | 0 de 351 | |

La regla ancha avisaría casi siempre de trabajadores que alguien detuvo a propósito. Cada
aviso cuesta un turno del coordinador, y un aviso que casi siempre sobra se aprende a
ignorar. La regla estrecha es la firma medida del caso real. Además deja la red de
reproducción intacta (sección 2.4). Lo que pierde queda en la sección 6.

**Extracción, en la frontera y sin lecturas nuevas.** Hoy `_read_transcript` ya lee la
ventana de 60 mensajes de cada sesión viva. El campo se deriva de esa misma carga.

- `timbre/transcripts.py` gana `_is_model_output`, `_entry_at` y `_turn_reply(payload, turn)`,
  que devuelve el veredicto y la hora de la última petición. `TranscriptRead` gana
  `last_turn_reply` y `last_turn_asked_at`. Se calcula sobre `parsed_turns.last_finished` con la
  carga final, también tras el reintento de ventana ancha y tras la relectura sin tope.
- `timbre/lector.py`, en `_transcripts`, los copia a la sesión con `replace`.
- `timbre/models.py` gana `TurnReply = Literal["answered", "unanswered", "unknown"]`,
  `VALID_TURN_REPLIES` por `get_args`, y `SessionSnapshot.last_turn_reply`/`last_turn_asked_at`,
  últimos campos, con `unknown` y `None` por omisión.
- `timbre/codec.py`. `choice` acepta `missing`, para que una Foto guardada sin la clave
  `last_turn_reply` cargue como `unknown`; `last_turn_asked_at` usa `moment(..., optional=True)`.

Forma propuesta de `_turn_reply`. No es código de este PR.

```python
def _turn_reply(payload, turn):
    """Devuelve (veredicto, hora de la última petición del turno)."""
    if turn is None:
        return "unknown", None
    transcript = payload.get("transcript")
    entries = transcript.get("entries") if isinstance(transcript, Mapping) else None
    if not isinstance(entries, list) or transcript.get("order", "oldest_first") != "oldest_first":
        return "unknown", None
    asked = replied = None  # (createdAt, posición) de la última petición y de la última respuesta
    for position, item in enumerate(entries):
        if not isinstance(item, Mapping) or item.get("turnId") != turn.id:
            continue
        at = _entry_at(item)  # createdAt interpretado; None si falta o no se entiende
        if at is None:
            return "unknown", None
        if _is_model_input(item):
            asked = (at, position)
        elif _is_model_output(item):
            replied = (at, position)
    if asked is None:
        return "unknown", None
    reply = "answered" if replied is not None and replied >= asked else "unanswered"
    return reply, asked[0]
```

**En el detector.** `timbre/detector.py` gana
`_dead_turn(session, captured_at, config, session_reports, reports_error)`, que aplica los
siete puntos, y la regla `_f10`, que emite el hecho, marca la sesión en `flagged` y entra en
`_RULES` antes de `_f1`. `_f10` ya recibe el proyecto y la Foto, así que filtra
`t.foto.pending_reports` por proyecto y sesión y lee `t.foto.reports_error` sin ninguna lectura
nueva a AO. Una función por regla, como manda AGENTS.md.

### 2.3 (c) Llave, fila de `KINDS`, texto, regla y fila de AGENTS.md

**Llave.** `keys.f10(project_id, session_id, turn_id)` devuelve
`f10:{project_id}:{session_id}:{turn_id}`. El turno es el episodio. La misma caída da la
misma llave en cada tick, y una segunda caída del mismo trabajador da otra.

**Fila de `KINDS`.**

| Campo | Valor | Por qué |
| --- | --- | --- |
| `targets` | `orchestrator` | Lo actúa el coordinador. |
| `edge` | `level` | Se deriva otra vez de cada Foto. Solo deja marca al entregarse. |
| `keeps_edge_on` | ninguno | No hay borde que conservar. |
| `counts_toward_streak` | `True` | Es un aviso que el coordinador debe contestar. |
| `covers_reports` | `False` | F10 nunca absorbe un F8. Son dos hechos distintos (trabajador caído frente a reporte sin entregar) con acciones distintas, y absorber el F8 escondería el reporte. Si hay un reporte que descarta F10 (posterior a la petición en `completed`, al fin del turno en `failed`), F10 no se emite y el F8 viaja solo (2.5). |
| `covers_idle` | `True` | Columna nueva. Un aviso entregado de este tipo responde también el F1 de la misma inactividad. Hoy ese comportamiento lo tenía solo F7, escrito en `decide._spoken_for_keys` (línea 550). |
| `groups_with` | ninguno | Va solo. |

`_spoken_for_keys` pasa a leer `KINDS[hecho.kind].covers_idle`. Sin la columna, F10 y F1
despertarían dos veces por la misma parada, y una tupla con dos tipos de hecho en `decide.py`
viola el lint `TestOneSourcePerKind`.

**Texto**, en `timbre/texts.py`. La parte flexible es el error. Se encoge con `fit_body` y la
acción siempre queda entera.

```text
[TIMBRE] F10_worker_dead (proj-caso): El último turno de
proj-caso-26 falló (2026-12-05T11:17:27Z; error: ACP session/prompt:
{"code":-32603,"message":"Internal error: OpenCode server is unavailable","da). Lee qué
alcanzó a hacer: ao session get proj-caso-26 --transcript 20. Reanúdalo con
ao send o lanza su relevo con ao spawn, sin cambiar de modelo.
```

| Variante | Longitud | Cabe en 400 |
| --- | --- | --- |
| Fallido, error real de 257 caracteres, identificadores de 25 y 28 caracteres | 400 | Sí |
| Fallido, `controller ended before the turn completed` | 345 | Sí |
| Fallido, sin `errorMessage` | 314 | Sí |
| Completado sin respuesta | 310 | Sí |
| Fallido, identificadores de 52 caracteres, error de 400 | 400 | Sí |
| Completado, identificadores de 70 caracteres | 439 | No |

La última fila es un límite que F6 ya comparte, porque nombra la sesión dos veces. El ejemplo
usa identificadores neutrales; con los identificadores reales, de 25 y 28 caracteres, la misma
plantilla mide 400.

**Regla del coordinador**, viñeta nueva en `rules/orchestrator.md`, después de `F9_worker_new`.

```text
- `F10_worker_dead`: el último turno de un trabajador vivo terminó sin respuesta propia. O
  falló por un error que no es un corte de AO ni una parada de proveedor, o terminó sin dejar
  ningún mensaje del asistente después de lo último que le pidieron. No suena si el trabajador
  dejó un reporte propio (`ao report`) después de esa petición, lo hayas visto o no. El
  trabajador sigue vivo y quieto, aunque tú hayas tenido actividad después. Lee qué alcanzó a
  hacer con `ao session get <id> --transcript 20`; reanúdalo con `ao send` o lanza su relevo con
  `ao spawn`, sin cambiar de modelo y conservando lo hecho (rama, PR y commits). Si el turno
  falló porque tú detuviste a ese trabajador y su trabajo ya lo cubre otro, no lo reanudes.
  Este aviso responde al `F1` de esa sesión y llega una vez por turno. Un reporte propio
  posterior llega como `F8_worker_report`, nunca como `F10_worker_dead`.
```

**Fila de AGENTS.md**, en la tabla «Rules and what enforces them».

```text
| A live idle worker whose last turn ended without its own reply (failed, or finished with no assistant message after what it was asked) wakes the coordinator once, however active the coordinator was afterwards, unless it wrote its own report (after the request when the turn completed, after the turn ended when it failed) or its stored reports could not be read; the notice answers the worker's F1 and never replaces the worker's F8 | `F10_worker_dead`, `_dead_turn` and the pending-report check in `timbre/detector.py`, `_turn_reply`/`last_turn_asked_at` in `timbre/transcripts.py`, `SessionSnapshot.last_turn_reply`/`last_turn_asked_at` and `covers_idle` in `timbre/models.py`; `tests/test_timbre_dead_turn.py::TestTheDeadWorkerOf20261205::test_the_worker_that_died_without_a_reply_wakes_the_coordinator_in_minutes`, `tests/test_timbre_dead_turn.py::TestTheDeadWorkerOf20261205::test_a_completed_turn_without_a_reply_and_a_later_report_delivers_the_f8_not_f10`, `tests/test_timbre_dead_turn.py::TestTheDeadWorkerOf20261205::test_a_failed_turn_with_a_report_before_it_ended_wakes_the_coordinator_once`, `tests/test_detector_dead_turn.py::TestDeadTurn::test_a_failed_turn_that_answered_is_not_dead` |
```

Los símbolos citados existen recién en la cabeza del PR de código. Por eso la fila va en ese
PR y no en este. `test_agents_md_cites_only_existing_symbols` lo exige.

### 2.4 (d) Umbral, falsos positivos e impacto

**Umbral.** 120 segundos desde el fin del turno, con `worker_idle_seconds`. Cumple el tope de
5 minutos del encargo y no añade un número nuevo a `DetectorConfig`. La espera da tiempo a
que un turno más nuevo reemplace al muerto antes de hablar. En el caso real el aviso sale en
el primer tick a partir de las 11:19:27Z, unas tres horas antes que F5.

**Sin caducidad.** F7 caduca a los 900 s porque suena aunque haya un sucesor corriendo, y un
corte viejo con sucesor ya no es noticia. F10 solo mira el último turno. Mientras lo sea, el
trabajador sigue caído y el coordinador sigue sin saberlo. Si Timbre estuvo apagado dos
horas, el aviso llega tarde, pero llega.

**Falsos positivos.** Cada caso del encargo, por qué no suena y qué lo prueba.

| Caso | Por qué no suena | Prueba |
| --- | --- | --- |
| Trabajó bien y reportó (F1, F8) | Su último turno tiene respuesta. | `test_a_failed_turn_that_answered_is_not_dead` |
| Terminó sin mensaje del asistente y escribió un reporte después (turno `completed`) | El reporte propio con `created_at >= last_turn_asked_at` descarta F10 (2.5); si sigue pendiente, va como F8. | `test_a_completed_turn_without_a_reply_and_a_later_report_delivers_the_f8_not_f10` |
| Reporte que el coordinador ya vio (turno `completed`) | `created_at` del reporte no supera el inicio del último turno del coordinador, así que el reporte descarta F10 y no genera F8. | `test_a_posterior_report_the_coordinator_already_saw_keeps_f10_silent` |
| Reportes de AO ilegibles (`reports_error`) | Sin evidencia de que no haya reporte, F10 queda en `unknown` y no suena; el tick sigue. | `test_a_dead_worker_with_unreadable_reports_does_not_sound` |
| Turno en curso | Hay turno abierto o `activity` distinta de `idle`. | `test_a_running_successor_or_a_busy_worker_is_not_dead` |
| `waiting_input` | `activity` no es `idle`. David ya recibe el aviso de actividad rara. | `test_a_waiting_input_worker_is_not_dead` |
| Terminado o mergeado | `is_terminated` o `status == "merged"`. | `test_a_terminated_or_merged_worker_is_not_dead` |
| Cuota o balance | El error es parada de proveedor. Y el proyecto en espera retiene todo hecho menos F4. | `test_a_provider_stop_is_never_f10`, `test_a_dead_worker_under_a_quota_wait_is_held` |
| Corte de AO (F7) | El error trae un marcador de corte. | `test_a_cut_turn_is_f7_and_never_f10` |
| Ventana que no alcanza la petición | `last_turn_reply` es `unknown`. | `test_a_turn_whose_prompt_is_not_in_the_window_stays_unknown` |

El caso simétrico con turno `failed` no es un falso positivo: un reporte escrito antes del fin
del turno no descarta F10, y el aviso sale a los 120 s (2.5). El caso real de la ronda 2 lo fija
con su cronología.

**Impacto en `state.json`.** Ninguna pieza nueva. La única memoria de F10 es su marca de
entrega en `sent_keys`, con la forma actual de `Mark`. La clave `spoken_for` de esa marca,
que ya existe, guarda el F1 que responde. Como `covers_reports` es `False`, la marca de F10 no
arrastra claves de F8: el F8 conserva su propia marca y su propio aviso. Un estado anterior a
F10 carga igual. Un estado escrito por F10 y leído por un build anterior (una reversión)
también. La clave `f10:` es opaca para ese build y `Marks.delivered` sigue respondiendo el F1.
No hay memo ni borde, así que no hay nada nuevo que pueda quedar atorado.

**Impacto en el códec de la Foto.** `SessionSnapshot.to_dict` escribe `last_turn_reply` y
`last_turn_asked_at` al final. `SCHEMA_VERSION` sigue en 1, como cuando se añadieron
`failed_turns` y `progress_readable`. Una Foto guardada sin esas claves carga `last_turn_reply`
como `unknown` y `last_turn_asked_at` como `None`, así que `timbre detect --foto` acepta las
capturas viejas y F10 no suena por ellas. `tools/redact_state.py` se niega a redactar un
prefijo de llave que no conoce, así que necesita `f10` en `KEY_LAYOUT`, `F10_worker_dead`,
`answered` y `unanswered` en `ENUM_VALUES`, y `last_turn_reply` y `last_turn_asked_at` en
`FIELD_NAMES`.

**Impacto en la red de reproducción.** Predicción: cero diferencias en 500 semillas y en los
60 dorados, sin tocar `tools/replay_diff.py` ni `tests/replay/golden/`. La base de la
predicción está en `tests/replay/harness.py`. La única fuente de entradas del mundo falso es
la operación `entry` de `apply_op`, que siempre escribe `role: "assistant"`. El mundo falso
nunca pide nada a un turno, así que `last_turn_reply` es `unknown` en todos y F10 no puede
sonar. El mundo falso sí escribe reportes (`tests/replay/harness.py:128-130` y
`tests/replay/scenarios.py:435-443`, con `checkpoint` incluido), pero como no tiene entradas de
petición, `last_turn_reply` queda `unknown` y F10 no se emite; el descarte por reporte de la
sección 2.5 tampoco altera la predicción, y `covers_reports=False` mantiene a F10 fuera de la
entrega del F8. Es una predicción, no una medición. El PR de código la convierte en compuerta
(sección 5). Si no se cumple, el PR no se entrega y se vuelve a este plan. Declarar la cascada
de la tabla C con una prueba mecánica es trabajo aparte y este plan no lo autoriza.

**Lo que la red no cubre.** F10 no se ejercita en la red de reproducción. Lo cubren las
pruebas por `read_foto`, `detect` y `run_tick` con la fixture real y los dobles de
`tests/support/`.

### 2.5 (e) Un reporte propio posterior descarta F10, y F10 nunca cubre F8

**El fallo que evita.** Un trabajador vivo y `idle` cuyo último turno terminó sin mensaje del
asistente, pero que después escribió un reporte propio con `ao report`, es exactamente el caso
«terminó bien y reportó» que el encargo excluye. Si F10 no mirara ese reporte, sonaría; y si
`covers_reports` fuera `True`, además se comería el F8 y mandaría al coordinador a reanudar a un
trabajador que ya había reportado. Es el patrón de
`tests/test_timbre_reports.py::TestTheReportThatNeverWokeAnyone` (turno terminado y reportes
posteriores fuera de él).

**Evidencia disponible en una sola Foto, sin lecturas nuevas.**

- `foto.pending_reports`: las filas que AO todavía tiene en `delivery_state='pending'` para la
  máquina. Las lee cada tick `timbre/reports.py` (`mode=ro` sobre `ao.db`), y cada fila trae
  `session_id`, `project_id`, `state` y `created_at`. No hay que leer nada más.
- `foto.reports_error`: se llena cuando esa lectura falla. Entonces `pending_reports` queda
  vacío y el tick sigue; la entrega ya emite `reports_unreadable`.
- `_coordinator_seen_at` y `_unseen_reports` (`timbre/detector.py`): la misma regla que F8 usa
  para separar un reporte visto de uno sin ver, por el inicio del turno más nuevo del
  coordinador (`seen_at`).
- `last_turn_asked_at`: la hora de la última petición del último turno, calculada por
  `transcripts.py` de la misma ventana que ya se lee.

**Descarte, distinto según el turno.** F10 exige `reports_error is None` y que ningún reporte
pendiente de esa sesión lo descarte, **lo haya visto ya el coordinador o no**: el descarte
ignora la separación visto/sin ver de `_unseen_reports`, así que también calla cuando
`created_at <= seen_at`. El corte cambia con el estado del turno:

- Turno `completed`: descarta un reporte con `created_at >= last_turn_asked_at`. El trabajador
  escribió algo después de lo que le pidieron, aunque fuera mientras el turno corría; el turno
  terminó bien y el trabajo siguió.
- Turno `failed`: solo descarta un reporte con `created_at >= ended_at`, con
  `ended_at = completed_at or started_at` (si `completed_at` es `None`, `started_at`). Un
  reporte escrito antes del fin del turno prueba actividad mientras corría, no que el
  trabajador sobreviviera al fallo. Reutilizar la regla de `completed` apagaría F10 en falso: es
  la cronología del P1 de la ronda 2 (petición 11:16:15Z, reporte 11:16:21Z antes del fallo,
  coordinador activo 11:16:30Z que lo deja visto sin F8 y calla F1, fallo 11:17:27Z; F10 debe
  salir a las 11:19:27Z).

**F10 no cubre F8.** `covers_reports` es `False` en la fila de `KINDS`. F10 y F8 son hechos
distintos con acciones distintas (reanudar al caído frente a leer el reporte), y el F8 conserva
su llave, su marca y su aviso. `covers_idle` sigue en `True`: F10 responde al F1 de la misma
inactividad. La interacción completa:

| Turno | Reporte escrito | F10 | F8 |
| --- | --- | --- | --- |
| — | Ninguno | Sí, si cumple los puntos 1 a 6 (el 7 se cumple sin reportes) | — |
| `completed` | `created_at >= last_turn_asked_at`, sin ver | No | Sí, su propio aviso F8 |
| `completed` | `created_at >= last_turn_asked_at`, ya visto (`created_at <= seen_at`) | No | No |
| `failed` | `created_at >= ended_at`, sin ver | No (sobrevivió al fallo) | Sí, aparte |
| `failed` | `created_at >= ended_at`, ya visto | No | No |
| `failed` | `created_at < ended_at` (mientras corría), ya visto | **Sí** (el fallo no deja prueba de vida) | No |
| `failed` | `created_at < ended_at`, sin ver | Sí (el turno murió) | Sí, aparte (dos episodios) |
| — | `reports_error` distinto de `None` | No: `unknown` | No |

**Degradación ante `reports_error`.** Si los reportes no se pudieron leer, no se puede afirmar
que no haya uno, así que F10 queda en `unknown` y no suena; el tick sigue y `reports_unreadable`
queda en la telemetría. Como F10 no caduca, el primer tick que vuelva a leer los reportes lo
evalúa otra vez. Es la misma regla conservadora que ya aplica `unknown` a `last_turn_reply`:
ante duda, no se despierta a nadie.

**Límite anotado (P2).** `_read_pending_reports` solo ve `delivery_state='pending'`. Un reporte
que AO ya entregó no deja rastro en la Foto; si llegó después de un turno sin respuesta, F10
podría sonar igual. Queda en la sección 6, con F1 y F5 de respaldo. Una fila de reporte
ilegible la descarta `_parse_report_row` y también podría ocultar un reporte; se anota igual.

## 3. Matriz de fallos

### 3.1 A qué nivel se mide cada condición

| Condición | Nivel | Por qué |
| --- | --- | --- |
| El último turno terminó sin respuesta | Turno, dentro de un trabajador | Es una propiedad de un turno con id. Ese id es el episodio y va en la llave. |
| Un reporte propio posterior descarta F10 | Trabajador, con el `created_at` del reporte frente a la petición (`completed`) o al fin del turno (`failed`) | El reporte es de una sesión y se compara con el reloj de esa misma sesión; el nivel es el trabajador, no el proyecto. |
| Ya pasaron 120 segundos | Trabajador, con el `captured_at` de la Foto | Un solo reloj por tick, como F1. El fin del turno es de un solo trabajador. |
| El trabajador está vivo y quieto | Sesión | Lo dice su ítem de `session ls` y su turno abierto. Mismo nivel que F6 y F9. |
| El proyecto espera al proveedor | Proyecto | La máquina de cuota decide por proyecto (`quota.blocked`). |
| El coordinador puede oírlo | Proyecto | Un coordinador ocupado o una escalada callan el proyecto entero. |
| Una lectura falló | Ítem (hueco `PROJECT`) o global (parada del tick) | Como hoy. Un proyecto no leído no se procesa. |

### 3.2 Lectura global de AO

`ao status`, `ao project ls` y la envoltura de `ao session ls`.

| Fallo | Qué pasa | Prueba |
| --- | --- | --- |
| Tiempo agotado (código 124), 429 o 5xx | TRANSIENT u OFFLINE. El tick termina en `daemon_offline`, no lee nada y no marca nada. El tick siguiente vuelve a leer y F10 sale si ya pasaron 120 s. | `TestOneClassification`, `test_a_dead_worker_waits_for_ao_to_come_back` |
| 401 o 403 | REJECTED en lectura global. Mismo camino. Nada se marca como perdido. | `TestOneClassification` |
| Respuesta vacía o sin `state` o sin `data` | CONTRACT. El tick termina en `cli_contract_error` con un Telegram por plantilla. Nada se marca. | `TestOneClassification` |
| AO apagado | Igual que el tiempo agotado. | `test_a_dead_worker_waits_for_ao_to_come_back` |

### 3.3 Lectura del transcript por sesión

`ao session get`, dos ventanas y la relectura sin tope.

| Fallo | Qué pasa | Prueba |
| --- | --- | --- |
| Tiempo agotado, 429 o 5xx | TRANSIENT. Hueco `PROJECT`. Ese proyecto no se procesa este tick y F10 no se deriva ni se marca. Al tercer ítem transitorio el tick para como OFFLINE. F10 sale en el primer tick que lea. Si el proyecto queda ciego 10 minutos, suena el Telegram de proyecto ilegible. | `test_a_failed_session_get_skips_only_its_project`, `test_three_transient_items_stop_the_tick_as_offline`, `test_a_dead_worker_in_an_unread_project_waits_for_the_next_tick` |
| 401 o 403 | REJECTED en lectura de ítem. Hueco `PROJECT`, sin Telegram. El proyecto vuelve a procesarse cuando se lea. A los 10 minutos ciega suena el Telegram de proyecto ilegible. | `test_a_dead_worker_in_an_unread_project_waits_for_the_next_tick` |
| «not found» | MISSING. Hueco `PROJECT`. La sesión desapareció. | `test_a_vanished_worker_skips_only_its_project` |
| Sin objeto `transcript` | CONTRACT. Hueco `PROJECT` y un Telegram por plantilla. | `TestTickIsolation` |
| Sin `turns`, en las dos ventanas | No es error. `last_turn` es `None`, `last_turn_reply` es `unknown`. F10 no suena. | `TestTurnReading`, `test_the_reply_is_read_from_the_widest_window` |
| Sin `entries`, o no es lista | `unknown`. F10 nunca afirma una caída cuya petición no pudo leer. | `test_a_missing_entries_list_stays_unknown` |
| Entrada del turno sin `createdAt` | `unknown`. | `test_an_entry_of_the_turn_without_a_date_stays_unknown` |
| Entradas sin `turnId` | No se atribuyen a ningún turno. Sin petición con el id de `T`, `unknown`. | `test_a_turn_whose_prompt_is_not_in_the_window_stays_unknown` |
| `hasMoreBefore` verdadero y la petición fuera de la ventana | `unknown`. Solo ocurre si el turno tiene más de 60 mensajes, y entonces tiene respuestas. | `test_a_turn_whose_prompt_is_not_in_the_window_stays_unknown` |
| `order` distinto de `oldest_first` | `unknown`. | `test_a_turn_whose_prompt_is_not_in_the_window_stays_unknown` |
| Estado de turno desconocido (`interrupted`) | Degrada como hoy. `last_turn` es `None` o un turno anterior. F10 no suena. | `TestTurnReading` |
| Turno terminado sin `completedAt` | La edad se mide desde `started_at`, como hace F7. | `test_a_failed_turn_without_completed_at_is_dated_from_its_start` |
| `errorMessage` recortado por el CLI | F10 no depende del error. El aviso muestra el texto recortado. La relectura sin tope sigue siendo solo para cuota. | `test_a_truncated_quota_error_is_read_again_without_cap` |
| Reloj hacia atrás | Edad negativa. Espera hasta cumplir 120 s. | `test_the_dead_worker_sounds_at_the_first_tick_past_the_grace` |
| Sesión terminada | No se lee su transcript, como hoy. F10 no aplica. | `TestTickIsolation` |

### 3.4 Ítem de `ao session ls`

| Fallo | Qué pasa | Prueba |
| --- | --- | --- |
| `activity` ausente o desconocida | Degrada a `unknown`. F10 pide `idle`, así que no suena. David recibe el aviso de actividad rara. | `test_missing_activity_degrades_to_unknown` |
| Falta un campo obligatorio | Hueco `PROJECT`. El proyecto no se procesa. | `TestTickIsolation` |
| Rol desconocido | La sesión se ignora y su proyecto se lee. | `test_unknown_role_is_ignored_and_both_projects_are_read` |

### 3.5 Códec, `state.json` y línea base

| Fallo | Qué pasa | Prueba |
| --- | --- | --- |
| Foto guardada sin `last_turn_reply` | Carga como `unknown`. F10 no suena por esa Foto. | `test_a_saved_foto_without_the_reply_loads_as_unknown` |
| Foto guardada sin `last_turn_asked_at` | Carga como `None`; sin petición fechada, `last_turn_reply` es `unknown` y F10 no suena. | `test_a_saved_foto_without_the_reply_loads_as_unknown` |
| `reports_error` con mensaje en la Foto | Las claves cargan igual; con el mensaje presente, F10 queda en `unknown`. | `test_a_dead_worker_with_unreadable_reports_does_not_sound` |
| `last_turn_reply` con valor fuera del tipo | `Foto.from_dict` lanza `ValueError` con el nombre del campo. `timbre detect --foto` responde `input_error`. El tick no pasa por ahí. | `test_an_unknown_reply_value_is_refused_by_name` |
| `state.json` de antes de F10 | Carga igual. No hay clave nueva que leer. | `TestTheStateFixturesLoad` |
| `state.json` de F10 leído por un build anterior | Las marcas `f10:` son inertes. El F1 sigue respondido. | `test_the_marks_of_a_rollback_answer_the_f1` |
| `state.json` versión 1 | Arranque en frío con el aviso de remigración, como hoy. F10 puede repetir un aviso por cada trabajador caído en ese momento. | `TestTheV1StateOnDisk` |
| `state.json` dañado | `state_error`. F10 no llega a evaluarse. | `TestStateAndCli` |
| `tools/redact_state.py` con una llave `f10:` | Sin registrar, la herramienta se detiene. Con `f10` en `KEY_LAYOUT`, redacta. | `test_the_redactor_knows_the_f10_key` |
| Marca de F10 con más de 7 días | La poda la quita, como toda marca. Un trabajador que siga caído desde hace una semana suena una vez más. | `Marks.prune`, `test_a_sticky_mark_survives_a_clock_jump_and_never_rewrites_the_v1_map` |
| Salto de reloj adelante | La edad ya cumple. F10 suena en ese tick. | `test_a_clock_jump_forward_sounds_once` |

### 3.6 Detector y piezas vecinas

| Pieza | Qué pasa con F10 | Prueba |
| --- | --- | --- |
| Cuota o balance en curso | El detector ya excluye esos errores. Y con el proyecto en espera, `retain` retiene F10 con `suppressed_quota_wait` y lo deriva otra vez cada tick. La espera se cierra con un turno sano, que es más nuevo, así que F10 no llega a sonar por ese turno. | `test_a_provider_stop_is_never_f10`, `test_a_dead_worker_under_a_quota_wait_is_held` |
| F7 | Se excluyen por el error. Una sesión puede tener F7 de un turno anterior y F10 del último en el mismo tick. Son episodios distintos. | `test_a_cut_turn_is_f7_and_never_f10` |
| F1 | En el mismo tick, `flagged` calla al F1. En ticks siguientes, `covers_idle` lo responde. | `test_a_dead_worker_that_f1_would_wake_gets_only_the_f10` |
| F8 | No se cubre (`covers_reports=False`). Un reporte posterior descarta F10 y el F8 viaja solo cuando sigue pendiente; un reporte viejo (antes de la petición) deja F10 y su propio F8 como dos avisos. | `test_a_completed_turn_without_a_reply_and_a_later_report_delivers_the_f8_not_f10`, `test_a_failed_turn_with_an_older_unseen_report_sounds_f10_and_f8_separately` |
| Reporte propio posterior, turno `completed` | Un `pending_report` de esa sesión con `created_at >= last_turn_asked_at` descarta F10, lo haya visto el coordinador o no. | `test_a_worker_that_reported_after_the_turn_is_not_f10` |
| Reporte previo al fallo, turno `failed` | Un reporte con `created_at < ended_at` no descarta F10 aunque ya esté visto; solo descarta uno con `created_at >= ended_at` (`ended_at = completed_at or started_at`). | `test_a_failed_turn_with_a_report_before_it_ended_still_sounds`, `test_a_failed_turn_that_reported_after_ending_is_not_f10` |
| Reportes de AO ilegibles | `foto.reports_error` distinto de `None` deja F10 en `unknown`: no suena, el tick sigue y emite `reports_unreadable`. | `test_a_dead_worker_with_unreadable_reports_does_not_sound` |
| F6 | No se solapan. F6 pide un trabajador trabajando y F10 uno quieto. | `TestHungTurnAndCutTurn` |
| Coordinador ocupado, en `waiting_input` o desconocido | Espera, con `deferred_active`, `deferred_not_idle` o el aviso de actividad rara. | `test_a_dead_worker_waits_for_a_busy_coordinator` |
| Coordinador terminado | Solo corre F4. F10 no suena. | `TestTheDispatchFlows` |
| Proyecto sin coordinador | No hay a quién despertar. No suena. | `TestEveryRowAsMeasured` |
| Proyecto silenciado | Retenido con `suppressed_silenced`, cada tick, como cualquier hecho. | `test_a_dead_worker_in_a_silenced_project_waits` |
| `--only-project` ajeno | El proyecto queda fuera de `View.processed`. No se deriva nada. | `test_a_dead_worker_outside_only_project_waits` |
| Racha y escalada | Cuenta para la racha. Tras una escalada el proyecto queda silenciado y F10 espera. | `TestTheThreeAlertPhases` |

### 3.7 Entrega, reinicio y despliegue

| Situación | Qué pasa | Prueba |
| --- | --- | --- |
| `ao send` correcto | Marca `sent`. El tick siguiente no reenvía. | `test_the_worker_that_died_without_a_reply_wakes_the_coordinator_in_minutes` |
| `ao send` falla | Marca `pending_send`. El tick siguiente intenta `--recover-only` con el mismo `client_message_id`. Tras dos fallos o un id desconocido, reenvía con el mismo id y AO lo deduplica. | `test_a_failed_send_is_recovered_once_with_the_same_client_message_id` |
| Corte del tick entre la marca y el envío | Queda `pending_send`. El tick siguiente recupera. Nunca hay dos entregas. | `TestEveryRetriedAlertLeavesTheQueueAtOnce` |
| Corte del tick tras el envío y antes de confirmar | Mismo camino de recuperación. | `test_timbre_recovery.py` |
| El coordinador reanuda al trabajador entre ticks | El turno muerto deja de ser el último. F10 ya no se deriva. No queda nada pendiente. | `test_a_resumed_worker_cancels_the_notice` |
| El trabajador se termina o se mergea | F10 deja de aplicarse. Si el coordinador se fue, suena F4. | `test_a_terminated_or_merged_worker_is_not_dead` |
| Ensayo en seco | Anuncia el envío y no escribe nada. | `test_the_dry_run_announces_the_send_and_writes_nothing` |
| `timbre detect --state-dir` | Muestra el mismo envío que daría el ensayo. | `test_the_preview_of_detect_shows_the_same_send` |
| Segundo despliegue | Las marcas siguen en el estado. No repite avisos. | `test_the_worker_that_died_without_a_reply_wakes_the_coordinator_in_minutes` |
| Reversión a un build sin F10 | Sin efectos. Ver 3.5. | `test_the_marks_of_a_rollback_answer_the_f1` |
| `rules sync` tras el merge | `rules check` da `in_sync: false` en todos los proyectos hasta sincronizar. F10 funciona igual, porque el texto del aviso se basta. | `TestCheckAndSyncProjectRules` |

### 3.8 Lectura de reportes de AO (`foto.pending_reports`)

`timbre/reports.py`, una conexión `mode=ro` por tick. Es la evidencia que descarta F10.

| Fallo | Qué pasa | Prueba |
| --- | --- | --- |
| `ao.db` ausente, sin sesiones o ruta vacía | `(), None`: no hay reportes ni error. F10 se decide con los puntos 1 a 6 y el 7 se cumple (no hay reportes); nada se marca perdido. | `tests/test_lector_reports.py::TestThePendingReportsRead` |
| Tiempo agotado, bloqueo o `sqlite3.Error` | `(), mensaje`: `foto.reports_error` queda puesto y el tick sigue (hoy ya emite `reports_unreadable`). F10 no se emite ese tick. | `TestThePendingReportsRead`, `test_a_dead_worker_with_unreadable_reports_does_not_sound` |
| Fila de reporte con campos que no son texto o fecha ilegible | `_parse_report_row` la descarta; podría ocultar un reporte y F10 sonar. P2 (sección 6). | `TestThePendingReportsRead` |
| Reporte con `created_at` posterior a `captured_at` | El descarte de F10 lo cuenta igual (supera el corte del turno: petición o fin), así que calla ante reloj adelantado. F8 lo ignora por `_unseen_reports`. | `test_a_future_dated_report_keeps_f10_silent` |
| `delivery_state` distinto de `pending` | No se lee; un reporte ya entregado no descarta F10. P2 (sección 6). | — |

## 4. El PR de código, `timbre/f10-worker-caido`

Un casillero se marca solo cuando existe su evidencia. Un archivo, una línea de registro o
la salida de una prueba.

**Archivos.**

- [ ] Editar `timbre/models.py`. `TurnReply`, `VALID_TURN_REPLIES`, `FactKind` con
  `F10_worker_dead`, `KindSpec.covers_idle`, la fila de `KINDS` (`covers_reports=False`) y
  `SessionSnapshot.last_turn_reply`/`last_turn_asked_at`.
- [ ] Editar `timbre/codec.py`. `choice(allowed, *, missing=None, early=False)`, para que una
  Foto sin `last_turn_reply` cargue como `unknown`. `last_turn_asked_at` usa
  `moment(..., optional=True)`, que ya convierte ausencia en `None`.
- [ ] Editar `timbre/transcripts.py`. `_is_model_output`, `_entry_at`, `_turn_reply` y
  `TranscriptRead.last_turn_reply`/`last_turn_asked_at`.
- [ ] Editar `timbre/lector.py`. `_transcripts` copia `last_turn_reply` y `last_turn_asked_at`.
- [ ] Editar `timbre/keys.py`. `f10`.
- [ ] Editar `timbre/detector.py`. `_dead_turn` (recibe los reportes de la sesión y
  `reports_error`, y elige el corte: `last_turn_asked_at` para `completed`,
  `completed_at or started_at` para `failed`), `_f10` y `_RULES` con `_f10` antes de `_f1`.
- [ ] Editar `timbre/texts.py`. `_F10_ACTION` y `f10_summary`.
- [ ] Editar `timbre/decide.py`. `_spoken_for_keys` lee `covers_idle`.
- [ ] Editar `tools/redact_state.py`. `KEY_LAYOUT`, `ENUM_VALUES`, `FIELD_NAMES`.
- [ ] Editar `rules/orchestrator.md`. La viñeta de la sección 2.3.
- [ ] Editar `AGENTS.md`. La fila de la sección 2.3.
- [ ] Crear `tests/fixtures/ao_0158_session_get_60_dead_turn.json` y su entrada en
  `tests/fixtures/README.md`.
- [ ] Crear `tests/test_lector_dead_turn.py`, `tests/test_detector_dead_turn.py`,
  `tests/test_timbre_dead_turn.py` y `tests/test_models_codec_dead_turn.py`.
- [ ] Editar `tests/test_kinds.py`, `tests/test_keys.py`, `tests/test_architecture.py`,
  `tests/test_lector.py`, `tests/test_rules.py`, `tests/test_fixtures_neutral.py`,
  `tests/test_tick_isolation.py` y `tests/test_replay_golden.py`.

**La fixture.** Copia recortada y redactada de
`ao session get proj-caso-26 --transcript 60 --cap 400 --json`, tomada el
2026-12-05 con AO 0.15.8. Conserva el turno `03be62…` con su estado, sus horas y su error, y
las entradas 355 a 358 con su secuencia, su hora, su `turnId`, su `role` y su `origin`. Quita
los dos turnos posteriores y las entradas 359 a 364, que no existían a las 11:19Z. Redacta el
texto de los mensajes, `clientMessageId`, `providerTurnId` y `ao.persistentEventId`, dejando
los contenedores. Sigue las reglas del README de fixtures. El README dice de qué caso viene.

**Tope de 1000 líneas.** `tests/test_models_codec.py` tiene 997, `tests/test_architecture.py`
994 y `tests/test_tools.py` 986. En esos tres se edita en sitio y no se añaden pruebas. Lo
nuevo va en los archivos nuevos del listado.

**Se ve.**

- [ ] El tick a las 11:19:26Z no envía nada y el de las 11:19:27Z envía un aviso F10 al
  coordinador `proj-caso-1`.
- [ ] El tick siguiente no envía nada.
- [ ] `events.jsonl` del segundo tick no tiene ningún evento de F10.
- [ ] En el mundo del turno `completed` sin mensaje con reporte posterior, el tick envía solo el
  F8 de ese reporte; `events.jsonl` no tiene ningún F10.
- [ ] En el mundo de la ronda 2 (turno `failed`, reporte de 11:16:21Z ya visto con el
  coordinador activo a las 11:16:30Z), el tick a las 11:19:27Z envía un solo F10 y ningún F8.

**Pruebas, por entrada pública.**

`read_foto`, en `tests/test_lector_dead_turn.py::TestTheDeadTurnReading`.

- [ ] `test_the_real_window_reads_the_failed_turn_and_its_missing_reply`
- [ ] `test_a_turn_whose_prompt_is_not_in_the_window_stays_unknown`
- [ ] `test_an_entry_of_the_turn_without_a_date_stays_unknown`
- [ ] `test_a_reply_after_a_later_prompt_is_answered`
- [ ] `test_a_prompt_after_the_reply_is_unanswered`
- [ ] `test_activities_that_are_not_messages_do_not_count_as_a_reply`
- [ ] `test_the_reply_is_read_from_the_widest_window`
- [ ] `test_a_missing_entries_list_stays_unknown`

`detect`, en `tests/test_detector_dead_turn.py::TestDeadTurn`.

- [ ] `test_the_dead_worker_of_20261205_is_a_fact_at_the_first_tick_past_the_grace`. A las
  11:19:26Z no hay hechos. A las 11:19:27Z hay uno, con la llave
  `f10:proj-caso:proj-caso-26:<id del turno>`, destino
  `orchestrator`, `event_at` a las 11:17:27Z y el texto de la sección 2.3.
- [ ] `test_a_completed_turn_without_a_reply_is_dead`
- [ ] `test_a_completed_turn_with_a_later_report_is_not_f10`. Turno `completed` sin mensaje
  del asistente y un `pending_report` de esa sesión con `created_at` posterior a la petición.
- [ ] `test_a_worker_that_reported_after_the_turn_is_not_f10`. Igual, pero el reporte ya lo vio
  el coordinador (`created_at <= _coordinator_seen_at`): no suena F10 ni F8.
- [ ] `test_a_dead_worker_with_unreadable_reports_does_not_sound`. `foto.reports_error`
  distinto de `None`: F10 queda en `unknown`.
- [ ] `test_a_future_dated_report_keeps_f10_silent`. Reporte con `created_at > captured_at`.
- [ ] `test_a_failed_turn_with_an_older_report_is_still_f10`. Reporte anterior a la petición:
  el turno murió igual y F10 suena.
- [ ] `test_a_failed_turn_with_a_report_before_it_ended_still_sounds`. Cronología de la ronda
  2: petición 11:16:15Z, reporte `needs_input` 11:16:21Z (antes del fin, ya visto por el
  coordinador a las 11:16:30Z), turno termina `failed` 11:17:27Z sin mensaje del asistente. A
  las 11:19:26Z no hay hechos; a las 11:19:27Z hay exactamente un F10.
- [ ] `test_a_failed_turn_that_reported_after_ending_is_not_f10`. Reporte con
  `created_at >= completed_at`: el trabajador sobrevivió al fallo, F10 calla.
- [ ] `test_a_failed_turn_that_answered_is_not_dead`
- [ ] `test_a_cut_turn_is_f7_and_never_f10`
- [ ] `test_a_provider_stop_is_never_f10`
- [ ] `test_a_running_successor_or_a_busy_worker_is_not_dead`
- [ ] `test_a_terminated_or_merged_worker_is_not_dead`
- [ ] `test_a_waiting_input_worker_is_not_dead`
- [ ] `test_a_dead_worker_that_f1_would_wake_gets_only_the_f10`
- [ ] `test_each_dead_turn_is_one_episode`
- [ ] `test_a_failed_turn_without_completed_at_is_dated_from_its_start`
- [ ] `test_a_clock_jump_forward_sounds_once`

`run_tick`, en `tests/test_timbre_dead_turn.py::TestTheDeadWorkerOf20261205`.

- [ ] `test_the_worker_that_died_without_a_reply_wakes_the_coordinator_in_minutes`. Es la
  prueba del DoD. Un `ao send --steer` al coordinador, de 400 caracteres o menos, sin
  Telegram, y nada en el segundo tick. El coordinador tiene actividad posterior a la del
  trabajador.
- [ ] `test_a_completed_turn_without_a_reply_and_a_later_report_delivers_the_f8_not_f10`. Es
  la prueba que exige el P1 de la revisión. Un trabajador vivo, `idle`, con turno `completed`
  sin mensaje del asistente y un reporte propio posterior a la petición: no sale F10 y el único
  envío es exactamente el F8 de ese reporte, con su llave `f8:` y su texto. Se arma con
  `_write_reports_db` de `tests/support`, como `TestTheReportThatNeverWokeAnyone`.
- [ ] `test_a_posterior_report_the_coordinator_already_saw_keeps_f10_silent`. El reporte tiene
  `created_at` anterior al inicio del último turno del coordinador: ni F10 ni F8.
- [ ] `test_a_failed_turn_with_an_older_unseen_report_sounds_f10_and_f8_separately`. Reporte
  anterior a la petición, sin ver: dos envíos, F10 y F8, cada uno con su llave.
- [ ] `test_a_failed_turn_with_a_report_before_it_ended_wakes_the_coordinator_once`. Cronología
  exacta de la ronda 2: petición 11:16:15Z, reporte `needs_input` 11:16:21Z que el coordinador
  deja visto con su turno de 11:16:30Z (sin F8 y con el F1 callado), turno termina `failed`
  11:17:27Z sin mensaje del asistente. Un solo `ao send` F10 a las 11:19:27Z, ninguno a las
  11:19:26Z, sin F8 ni Telegram. El reporte previo no demuestra que sobreviviera al fallo.
- [ ] `test_a_dead_worker_with_unreadable_reports_waits`. `reports_error` puesto: el tick
  termina `ok`, no envía F10 y emite `reports_unreadable`.
- [ ] `test_the_coordinator_hears_it_once_where_f1_would_also_sound`. Trabajador con
  `lastActivityAt` a las 11:17:27Z. Un envío en el primer tick y ninguno en el segundo. La
  marca `f10:` trae en `spoken_for` la llave
  `f1:proj-caso:proj-caso-26:2026-12-05T11:17:27Z`.
- [ ] `test_the_tick_reads_ao_the_same_number_of_times_as_before`. Una lectura de
  `session get` por trabajador, igual que en `main`.
- [ ] `test_a_resumed_worker_cancels_the_notice`
- [ ] `test_a_failed_send_is_recovered_once_with_the_same_client_message_id`
- [ ] `test_the_dry_run_announces_the_send_and_writes_nothing`
- [ ] `test_the_preview_of_detect_shows_the_same_send`
- [ ] `test_a_queued_sibling_neither_hides_the_dead_turn_nor_breaks_the_tick`

`run_tick`, en `tests/test_tick_isolation.py`.

- [ ] `test_a_dead_worker_in_an_unread_project_waits_for_the_next_tick`
- [ ] `test_a_dead_worker_under_a_quota_wait_is_held`
- [ ] `test_a_dead_worker_in_a_silenced_project_waits`
- [ ] `test_a_dead_worker_waits_for_a_busy_coordinator`
- [ ] `test_a_dead_worker_outside_only_project_waits`
- [ ] `test_a_dead_worker_waits_for_ao_to_come_back`

`Ledger` y códec, en `tests/test_models_codec_dead_turn.py` y `tests/test_ledger.py`.

- [ ] `test_a_saved_foto_without_the_reply_loads_as_unknown`
- [ ] `test_an_unknown_reply_value_is_refused_by_name`
- [ ] `test_the_marks_of_a_rollback_answer_the_f1`
- [ ] `test_the_redactor_knows_the_f10_key`, en `tests/test_fixtures_neutral.py`

**Tablas existentes que se amplían.**

- [ ] `tests/test_kinds.py`. 13 filas. La fila de F10 con literales y `covers_reports=False`
  (F10 no absorbe F8). `covers_reports` vale `True` solo en F1, F6 y F7. La columna `covers_idle`
  vale `True` solo en F7 y F10.
- [ ] `tests/test_keys.py`. El literal de `keys.f10` y su analizador en `_PARSERS`.
- [ ] `tests/test_architecture.py`. `f10:` en `KEY_PREFIXES`.
- [ ] `tests/test_lector.py`. El par `TurnReply` y `VALID_TURN_REPLIES`.
- [ ] `tests/test_rules.py`. `F10_worker_dead`, `sin respuesta`, `reporte propio` y
  `responde al` entre los textos obligatorios de las reglas.
- [ ] `tests/test_replay_golden.py`.
  `test_the_replay_world_never_asks_a_turn_anything`. Aplica una operación `entry` a un mundo
  nuevo y comprueba que la entrada guardada es `role: "assistant"`. Recorre las 500 semillas
  y comprueba que ninguna operación `entry` trae `role`. Si un día el mundo falso escribe
  peticiones, esta prueba falla y avisa de que F10 va a sonar en la red.

## 5. Compuertas del PR de código

El PR de código se entrega solo con estas seis.

1. **Suite en verde.** `C:\Python314\python.exe -m unittest discover -s tests -q`. Salida
   pegada en el PR.
2. **Falla antes, pasa después.** Los cuatro archivos de pruebas nuevos, corridos sobre
   `main`, fallan. Sobre la rama, pasan. Las dos salidas, pegadas en el PR.
3. **Red de reproducción intacta.**
   `C:\Python314\python.exe tools/replay_diff.py --base 89d65b0 --seeds 500 --state-bytes`
   termina con `500 semillas, 0 con diferencias no declaradas`, sin tocar
   `tests/replay/golden/`. Si no, el PR no se entrega.
4. **Líneas de código.** Las dos tablas de `tools/medir_codigo.py timbre/*.py`, antes y
   después, en la descripción del PR.
5. **Sin lectura nueva.** `test_the_tick_reads_ao_the_same_number_of_times_as_before` en
   verde.
6. **El reporte propio descarta F10 solo cuando corresponde, y F10 nunca cubre F8.**
   `test_a_failed_turn_with_a_report_before_it_ended_wakes_the_coordinator_once` y
   `test_a_completed_turn_without_a_reply_and_a_later_report_delivers_the_f8_not_f10` en
   verde, con sus salidas fallando en `main` y pasando en la rama pegadas en el PR. Cubren los
   P1 de las rondas 1 y 2: `completed` con reporte entrega el F8; `failed` con reporte previo al
   fin del turno suena F10.

La revisión sigue la política de AGENTS.md. Revisor `kimi`, tope de 3 rondas, solo bloquean
los P0 y P1 reales.

Después de desplegar, el coordinador comprueba en cada máquina `commit=<sha>` y `status=ok`
en el siguiente tick, sincroniza las reglas y confirma `in_sync: true`. Si F10 suena en ese
primer tick, es un trabajador que ya estaba caído. Con los datos del 2026-12-05 no habría
ninguno.

## 6. Riesgos y seguimiento

Ninguno bloquea la primera versión. Van a un issue de seguimiento antes del merge del PR de
código.

| # | Riesgo | Medida | Mitigación |
| --- | --- | --- | --- |
| 1 | Un trabajador detenido a propósito antes de responder dispara F10. | 5 de 14 turnos `controller ended` no tienen respuesta. | El aviso trae el error y la regla dice qué hacer si fue uno mismo. Un aviso por turno. |
| 2 | Un turno que falló después de responder no suena. | 0 casos no deliberados en la tabla B. | F1 y F5 siguen de respaldo. Revisar con más datos. |
| 3 | Un turno sin entrada de petición queda `unknown`. | 5 de 358 turnos terminados. | F1 y F5. Si aparece un caso real, añadir atribución por hora. |
| 4 | `interrupted`, `recovered` y un sucesor en cola que nunca arranca quedan sin cubrir. | 3, 0 y 1 casos. | `interrupted` ya es ajeno a `TurnState` hoy. Issue aparte. |
| 5 | F9 y F10 pueden salir en el mismo tick para el mismo trabajador. | Sin medir. | Dos avisos puntuales. |
| 6 | F7 de un turno anterior y F10 del último, en el mismo tick. | Sin medir. | Dos episodios distintos. |
| 7 | Identificadores de más de 57 caracteres no caben en 400. | Los reales miden de 25 a 28. | Límite compartido con F6. |
| 8 | La red de reproducción no ejercita F10. | Por construcción. | La prueba de alambre de la sección 4 y las pruebas por `run_tick`. |
| 9 | Un trabajador caído más de 7 días suena una vez por semana. | La poda de marcas. | Igual que F6 y F7. |
| 10 | Un reporte que AO ya entregó (`delivery_state` distinto de `pending`) no deja rastro en la Foto; si llegó tras un turno sin respuesta, F10 podría sonar. | `_read_pending_reports` solo lee los pendientes. | P2. F1 y F5 de respaldo; ese reporte ya llegó al coordinador por la vía normal. |
| 11 | Una fila de reporte ilegible la descarta `_parse_report_row` y podría ocultar un reporte, dejando sonar F10. | Sin medir. | P2. Revisar con más datos; F1 y F5 de respaldo. |

Los P2 de la ronda 1 del revisor siguen anotados para el issue de seguimiento, con la razón: las
detenciones deliberadas (#1), los estados `interrupted`/`recovered` y el sucesor en cola que
nunca arranca (#4), los identificadores que desbordan 400 caracteres (#7), la poda a siete días
(#9) y la red de reproducción que no ejercita F10 (#8), que se acepta mientras sigan las pruebas
del caso real por `read_foto`, `detect` y `run_tick` más la compuerta de 500 semillas.

## Apéndice A. Evidencia y cómo repetirla

Los números de la sección 0.5 son una foto de AO del 2026-12-05 y cambian solos. Los scripts
usan el paquete del worktree y solo leen. Imprimen agregados, no contenido.

**A. Trabajadores vivos hoy.**

```python
from timbre.lector import read_foto
from timbre.detector import is_cut_turn_error
from timbre.quota import is_quota_error
foto = read_foto(repo_cache_path=None).foto
live = [s for s in foto.sessions if s.role == "worker" and not s.is_terminated]
print(len(foto.projects), len(foto.sessions), len(live))
print(sum(1 for s in live if s.status != "merged"))
dead = [s for s in live if s.status != "merged" and s.last_turn is not None
        and s.last_turn.state == "failed"
        and not is_cut_turn_error(s.last_turn.error) and not is_quota_error(s.last_turn.error)]
print(len(dead))
```

**B. Forma de los turnos.**

<details>
<summary>Script de la tabla B</summary>

```python
import json, subprocess
from timbre.lector import read_foto, resolve_ao_binary
from timbre.detector import is_cut_turn_error
from timbre.quota import is_quota_error
foto = read_foto(repo_cache_path=None).foto
ao = resolve_ao_binary()
def raw(sid):
    r = subprocess.run([ao, "session", "get", sid, "--transcript", "60", "--cap", "400", "--json"],
                       capture_output=True, timeout=40, stdin=subprocess.DEVNULL)
    return json.loads(r.stdout.decode("utf-8").lstrip("\ufeff"))
def is_input(e): return e.get("role") == "user" or e.get("origin") in ("human", "automation")
def is_reply(e): return e.get("role") == "assistant"
for s in foto.sessions:
    if s.role != "worker":
        continue
    tr = raw(s.id).get("transcript") or {}
    ents = [e for e in (tr.get("entries") or []) if isinstance(e, dict)]
    for t in tr.get("turns") or []:
        if t.get("state") not in ("completed", "failed", "recovered"):
            continue
        mine = [e for e in ents if e.get("turnId") == t.get("id")]
        err = t.get("errorMessage") or ""
        if t["state"] != "failed":
            tag = t["state"]
        elif is_cut_turn_error(err):
            tag = "corte"
        elif is_quota_error(err):
            tag = "cuota"
        else:
            low = err.lower()
            tag = ("controller_ended" if "controller ended" in low
                   else "request_cancelled" if "request cancelled" in low else "otro")
        print(tag, any(is_input(e) for e in mine), any(is_reply(e) for e in mine))
```

</details>

**C. Red de reproducción con una regla «falló y ya» solo en memoria.**

<details>
<summary>Script de la tabla C</summary>

```python
import sys, tempfile
from pathlib import Path
from types import MappingProxyType
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]  # ROOT es la raíz del worktree
from replay.scenarios import generate
from replay.harness import run_scenario
import timbre.models as M, timbre.detector as D, timbre.decide as C
from timbre.quota import is_quota_error
tmp = Path(tempfile.mkdtemp(prefix="f10-exp-"))
only = [s for s in range(1, 501) if "other_failure" in generate(s).features]
base = {s: run_scenario(generate(s), tmp / f"base-{s}") for s in only}
KIND = "F10_worker_dead"
row = M.KindSpec(kind=KIND, targets=frozenset({"orchestrator"}), edge="level",
                 keeps_edge_on=frozenset(), counts_toward_streak=True, covers_reports=True)
for mod in (M, D, C):
    mod.KINDS = MappingProxyType({**dict(mod.KINDS), KIND: row})
_orig = D.detect
def detect(foto, **kw):
    det = _orig(foto(foto, **kw) if False else foto, **kw)
    extra, flagged = [], set()
    idle = kw.get("config", M.DetectorConfig()).worker_idle_seconds
    for s in foto.sessions:
        t = s.last_turn
        if (s.role != "worker" or s.is_terminated or s.status == "merged" or t is None
                or t.state != "failed" or D.is_cut_turn_error(t.error) or is_quota_error(t.error)):
            continue
        if (foto.captured_at - (t.completed_at or t.started_at)).total_seconds() < idle:
            continue
        if not any(o.role == "orchestrator" and not o.is_terminated and o.project_id == s.project_id
                   for o in foto.sessions):
            continue
        flagged.add(s.id)
        extra.append(M.Hecho(kind=KIND, project_id=s.project_id, target="orchestrator",
                             orchestrator_id=next(o.id for o in foto.sessions if o.role == "orchestrator"
                                                  and not o.is_terminated and o.project_id == s.project_id),
                             fact_key=f"f10:{s.project_id}:{s.id}:{t.id}", detected_at=foto.captured_at,
                             summary="f10", session_id=s.id, event_at=t.completed_at or t.started_at))
    kept = [h for h in det.hechos
            if not (h.session_id in flagged and h.kind in ("F1_worker_idle", "F8_worker_report"))]
    return D.Detection(hechos=tuple(kept) + tuple(extra), held_ci=det.held_ci)
D.detect = detect
C.detect = detect
head = {s: run_scenario(generate(s), tmp / f"head-{s}") for s in only}
print(len(only), sum(1 for s in only if base[s] != head[s]))
```

</details>

La versión corrida también añadió `spoken_for` para F10 y comparó los envíos añadidos con
`_NOTICE` de `tools/replay_diff.py`. Ninguno dejó de ser `F10_worker_dead`.

## Apéndice B. Alternativas descartadas

| Alternativa | Por qué se descartó |
| --- | --- |
| Extender F7 a todo turno fallido | Sección 2.1. |
| Regla ancha, «falló y ya» | 22 de 23 avisos serían detenciones deliberadas. 37 semillas de 500 cambian, con escaladas y recuperaciones que no se pueden declarar con prueba mecánica. |
| Excluir por texto las detenciones deliberadas | `controller ended` también aparece al reanudar un harness muerto. Una lista de exclusión deja sordas las muertes con textos nuevos. |
| Un umbral nuevo, de 5 minutos | Añade un número a `DetectorConfig` para algo que `worker_idle_seconds` ya responde. |
| Caducidad como la de F7 | F10 solo mira el último turno. Con caducidad, un reinicio de Timbre de más de 15 minutos perdería el aviso. |
| Memo y borde nuevos, como F7 | F10 se deriva de cada Foto mientras el turno siga siendo el último. No hace falta memoria, y la memoria es lo que puede quedarse atorado. |
| Atribuir entradas al turno por hora, no por `turnId` | 353 de 358 turnos con petición la traen con su `turnId`. Por hora se complica con turnos superpuestos. Queda como opción si aparece un caso real (riesgo 3). |
| Declarar la diferencia en la red con una prueba por cascada | Es trabajo aparte, frágil, y este plan no lo necesita. |
| Bajar el umbral de F5 | Despertaría al coordinador por cualquier proyecto quieto, no solo por un trabajador caído. |
| Relax the F1 condition | F1 calla por diseño cuando el coordinador acaba de mandar trabajo. |

## Apéndice C. Lecturas y principios

**Lecturas obligatorias antes de editar.** `AGENTS.md` completo. `rules/orchestrator.md`
§Compuerta de plan. `timbre/transcripts.py`, `timbre/detector.py` y `timbre/decide.py`
enteros. `tests/test_detector_turns.py` y `tests/test_timbre.py::TestHungTurnFromTheRealStop`
como modelo de las pruebas nuevas. `tests/fixtures/README.md`.

**Principios que cambiaron una decisión.**

- Fix Root Causes. Reproducir y medir antes de diseñar. Cambió el criterio de «fallido» a
  «fallido y sin respuesta».
- Model the Domain. `last_turn_reply` con tres valores en vez de dos banderas, y
  `covers_idle` como columna de `KINDS` en vez de una tupla en `decide.py`.
- Boundary Discipline y Type System Discipline. El dato de AO se interpreta en
  `transcripts.py`, que es la única frontera, y el detector lee un tipo.
- Laziness Protocol. Sin lectura nueva a AO, sin umbral nuevo, sin memo ni borde. Reutiliza
  `worker_idle_seconds`, `is_cut_turn_error`, `is_quota_error` y `fit_body`.
- Test Behavior, Not Implementation. Las pruebas entran por `read_foto`, `detect` y
  `run_tick` y afirman literales.
- Prove It Works. La prueba del caso real falla en `main`. La red debe dar cero. El tick lee
  AO las mismas veces.
- Encode Lessons in Structure. La prueba de alambre de la red de reproducción.
