# Plan: Timbre deja de avisar «atorado» cuando el encargo ya cerró

Autor: Gemini 4 Neon (implementador Fase 0), 2026-12-06. Fase 0 del encargo
de cierre de encargo. Este PR trae solo este archivo.
Base: `main` en `e6b79a7`. El código va en otro PR, desde la rama `timbre/cierre-encargo`.

## Cómo leer este plan

Las secciones 0 a 2 presentan la evidencia empírica, deciden la señal explícita de cierre
y fijan las firmas, tipos y reglas. La sección 3 es la matriz de fallos para cada frontera,
según `rules/orchestrator.md` §Compuerta de plan. La sección 4 detalla la secuencia TDD,
los archivos y las pruebas del PR de código. La sección 5 fija las compuertas de entrega,
despliegue y dogfooding. La sección 6 anota los límites P2. Los apéndices documentan la
evidencia reproducible, las alternativas descartadas y los principios aplicados.

Este cambio se verifica en tres planos. Unidad: la suite completa en verde. Real: el caso
de `proj-caso` a través de `read_foto`, `detect` y `run_tick` (falla en `main` y pasa en
la rama), la red de reproducción de 500 semillas con cero diferencias no declaradas y el
dogfooding en producción. Coste: cero lecturas nuevas a AO en ticks normales.

## 0. Punto de partida, medido

### 0.1 Líneas de código en la base

`python3 tools/medir_codigo.py timbre/*.py` sobre `e6b79a7`:

```text
total 11361 | código 8878 | docs+comentarios 958 | en blanco 1525
```

Este PR no toca código ni pruebas. Archivos cerca del tope de 1000 líneas (`AGENTS.md` y
`tests/test_architecture.py::TestNoCodeFileExceeds1000Lines`):

| Archivo | Líneas en `e6b79a7` | Regla en el PR de código |
| --- | --- | --- |
| `tests/test_models_codec.py` | 1000 | Editar solo en sitio (+0 líneas). Pruebas nuevas en `tests/test_models_codec_closure.py`. |
| `tests/test_architecture.py` | 994 | Añadir `"f11:"` en `KEY_PREFIXES` en sitio (+0 líneas). |
| `tests/test_tools.py` | 986 | No crecer. Pruebas de redacción en `tests/test_fixtures_neutral.py` (134 líneas). |
| `tests/test_rules.py` | 906 | Margen de 94 líneas; añadir solo los tokens de la nueva sección. |
| `timbre/decide.py` | 871 | Solo +1 línea en `_notices_for`. |
| `timbre/lector.py` | 794 | Solo +1 línea en `_transcripts`. |
| `timbre/detector.py` | 757 | Margen de 243 líneas; ninguna función pasa de 80 líneas. |

### 0.2 El caso real, leído en producción (solo lectura)

Registros de `<state_dir>/events.jsonl` en MacBook Pro el 2026-12-06 y metadatos de AO
0.15.9 para `proj-caso` (identificadores neutralizados):

| Hora (UTC) | Dónde | Qué ocurrió |
| --- | --- | --- |
| 10:01:10Z | `ao.db` (`reports`) | El trabajador de auditoría `proj-caso-20` (sin PR) dejó un reporte `needs_input` en `delivery_state='pending'`. |
| 10:01:40Z | `events.jsonl` | Timbre envió `F8_worker_report` al coordinador `proj-caso-1`. |
| 10:02:46Z | `proj-caso-1` | El coordinador cerró el encargo en su chat (18 PRs integrados, 0 PRs abiertos), sin matar a `proj-caso-20` ni dejar señal en AO. |
| 12:03:39Z | `events.jsonl` | Sonó `F5_stalled_2h` (Telegram a David + `ao send` al coordinador, `last_move=10:02:46Z`). |
| 12:04:04Z | `proj-caso-1` | El coordinador respondió que el encargo estaba cerrado. Esa respuesta movió `lastActivityAt` a las 12:04:04Z. |
| 14:04:25Z | `events.jsonl` | Sonó `F5_stalled_2h` por segunda vez (`last_move=12:04:04Z`). El coordinador respondió a las 14:04:54Z. |
| 16:05:15Z | `events.jsonl` | Sonó `F5_stalled_2h` por tercera vez (`last_move=14:04:54Z`). El coordinador respondió a las 16:05:41Z. |
| 17:18:05Z a 17:18:54Z | `ao session ls` | Se terminaron el coordinador (17:18:05Z) y sus sesiones; `ao session kill` actualizó `lastActivityAt` y `updatedAt` de `proj-caso-20` al instante de cierre (`17:18:38Z`). |
| 17:31:19Z | `events.jsonl` | Sonó `F4_orch_terminated` hacia David porque el coordinador se cerró antes de terminar al último trabajador vivo. |

En el mismo `events.jsonl` aparecen otros dos proyectos con el mismo bucle: `proj-b` (6
eventos F5 en 3 rondas el 2026-12-01) y `proj-c` (6 eventos F5 en 3 rondas el 2026-12-06).

**Causa raíz confirmada en el código:**

- `_has_pending_work` (`timbre/detector.py:159-168`) devuelve `True` siempre que exista un
  trabajador vivo con `status != "merged"`. Un trabajador de auditoría o revisión sin PR
  nunca pasa a `merged` y queda vivo e `idle` para siempre.
- `_f5` (`timbre/detector.py:634-661`) calcula `last_move` como el máximo `last_activity_at`
  de las sesiones vivas. Al contestar cada aviso F5, el coordinador mueve `last_move` y
  reinicia el reloj de 7200 segundos en un bucle infinito.
- `proj-caso` tiene hoy 1759 caracteres de reglas manuales antes de
  `<!-- TIMBRE-RULES:BEGIN -->` y un cierre válido `<!-- TIMBRE-RULES:END -->`.
  `merge_managed_block` (`timbre/rules.py:127-165`) reemplaza solo el rango entre ambos
  marcadores y conserva intacto el prefijo manual.

### 0.3 Verificación empírica de `ao report --done` (AO 0.15.9)

Verificación ejecutada en solo lectura antes de diseñar la señal, sobre `ao` versión
`0.15.9` (`commit b9504148a7f8`, compilado `2026-12-02T17:40:09Z`) y `ao.db` abierta en
`mode=ro`:

1. **Ayuda del CLI y documentación local (`ao report --help`).** El comando declara:
   `Report worker progress to the orchestrator`. Acepta `--checkpoint`, `--needs-input`,
   `--stuck`, `--done` y `--note` (máximo 1000 caracteres).
2. **Esquema real de la tabla `reports` en `ao.db`.** Tiene 18 columnas: `id`, `session_id`,
   `project_id`, `state`, `note`, `message`, `created_at`, `delivery_state`, `available_at`,
   `settlement_deadline`, `repeat_count`, `claim_token`, `claimed_at`, `delivery_attempts`,
   `acknowledged_at`, `last_error`, `delivery_batch_id` y `unacknowledged_attempts`. Sus
   restricciones `CHECK` fijan `state IN ('', 'checkpoint', 'needs_input', 'stuck', 'done')`,
   `length(note) <= 1000` y `settlement_deadline IS NOT NULL` cuando `state = 'done'`.
3. **Filas reales en `ao.db` por tipo de sesión (`sessions.kind`).** Hay 15 sesiones
   `orchestrator` y 100 sesiones `worker`. Existen 175 filas en `reports`, todas de
   `worker`: 122 `needs_input` (56 `acknowledged`, 66 `pending`), 35 `done` (15
   `acknowledged`, 20 `pending`), 16 `checkpoint` (13 `acknowledged`, 3 `pending`) y 2 de
   texto libre sin `state` (1 `acknowledged`, 1 `pending`). Hay **0 reportes de sesiones
   `orchestrator`**, incluso en `proj-caso`, cuya regla manual pedía al coordinador correr
   `ao report --needs-input`.
4. **Validación en el servidor de AO.** La inspección en solo lectura de
   `github.com/aoagents/agent-orchestrator/backend/internal/service/report.(*Service).Create`
   en el binario `ao` (`0x100a6fbd0` a `0x100a6fc38`) comprueba literalmente
   `len(session.Kind) == 6 && session.Kind == "worker"`. Cualquier sesión con otro `kind`
   (incluido `orchestrator`) es rechazada con el código `REPORT_WORKER_REQUIRED` y el error
   `"Reports can only be created by worker sessions"`.

**Conclusión empírica:** AO 0.15.9 **no acepta ni persiste** `ao report --done` (ni ningún
otro `ao report`) desde una sesión `orchestrator`. El diseño debe usar una señal explícita
alternativa que el coordinador pueda emitir en las tres máquinas y que Timbre lea sin
romper sus invariantes.

### 0.4 Mediciones de soporte para la señal alternativa

Todas en solo lectura sobre la MacBook Pro con AO 0.15.9:

- **Modo de sesión de coordinadores.** 15 de 15 sesiones `orchestrator` en `ao.db` usan
  `session_mode = 'chat'` (transcript durable disponible vía CLI público).
- **Lectura ya existente en cada tick.** `_transcripts` (`timbre/lector.py:595-626`) ya
  llama a `ao session get <id> --transcript 60 --cap 400 --json` sobre **todas** las
  sesiones vivas, incluidos los coordinadores.
- **Esquema real de cada entrada del asistente en `ao session get`.** Campos observados:
  `id` (UUID de 36 caracteres), `sequence` (int), `turnId` (UUID), `createdAt` (RFC3339
  UTC), `role` (`"assistant"`), `kind` (`"message"`), `origin` (`"provider"`),
  `streaming` (bool), `text` (str) y, cuando el CLI recorta un texto largo, `truncations`
  (`[{"field": "text", "originalChars": N, "keptChars": 400, "strategy": "head_tail"}]`).
- **Comportamiento real de `--cap 400`.** Con `strategy: "head_tail"`, AO 0.15.9 conserva
  los primeros ~145 caracteres y los últimos ~145 caracteres de `text`, insertando en el
  medio el marcador literal
  `[... N chars omitted; full entry: ao session get <id> --transcript 1 --before <seq> --cap 0 ...]`.
  Si el coordinador pusiera una línea de cierre de más de 145 caracteres al final de un
  mensaje largo, el prefijo de la señal caería dentro de la omisión. Poner la señal en la
  **primera línea** garantiza que el prefijo siempre sobrevive en los primeros 145
  caracteres bajo `--cap 400`.
- **Origen de `ao send --steer`.** Los avisos de Timbre y de `timbre rules sync` entran al
  transcript del coordinador con `role: "user"`, `origin: "human"` y `clientMessageId` de
  24 caracteres hexadecimales (no `origin: "automation"`). Por eso un mensaje de usuario no
  sirve por sí solo para reabrir un encargo.
- **Disponibilidad del CLI de Timbre desde otros proyectos.** `which timbre` devuelve
  `None`, `/usr/bin/python3` en macOS es `Python 3.9.6` (Timbre exige 3.12+) y la carpeta
  de producción cambia en cada máquina (`AGENTS.md` §Where the tick runs).

## 1. Meta, alcance y premisas

**Meta.** Que cuando un coordinador vivo declare explícitamente el cierre de un encargo y
no quede ningún trabajo pendiente posterior ni PR propio abierto, Timbre deje de emitir
`F5_stalled_2h` (y avisos obsoletos previos al cierre) para ese proyecto y envíe a David
exactamente **un** Telegram de cierre con el resumen. Cualquier trabajo nuevo o
reapertura explícita vuelve a abrir el proyecto de forma automática, y un segundo cierre
vuelve a mandar un Telegram nuevo.

**Alcance del PR de código.**

1. Parseo de la señal explícita de cierre y reapertura en el transcript del coordinador
   (`timbre/transcripts.py`, `timbre/models.py`, `timbre/lector.py`).
2. Regla de proyecto cerrado y hecho nuevo `F11_project_closed` (`timbre/detector.py`,
   `timbre/models.py`, `timbre/keys.py`, `timbre/texts.py`, `timbre/decide.py`,
   `timbre/ledger.py`).
3. Soporte de neutralidad en `tools/redact_state.py` y nueva fixture redactada del caso
   real en `tests/fixtures/`.
4. Reglas sincronizadas de cierre ordenado y limpieza en `rules/orchestrator.md`, y fila
   nueva en `AGENTS.md`.
5. Suite TDD completa llamando a las entradas públicas (`read_foto`, `detect`, `run_tick`,
   `sync_project_rules`).

**Fuera de alcance.** Todo lo listado en la sección 6.

## 2. Decisiones de diseño

### 2.1 Dos formas candidatas y elección de la señal (aplicando `architect`)

Descartado `ao report --done` por `REPORT_WORKER_REQUIRED` (sección 0.3), se compararon
dos arquitecturas concretas.

**Forma A (elegida): declaración estructurada en el transcript del coordinador.**
El coordinador escribe en su mensaje final, en la primera línea, columna 0 y fuera de
bloques de código:

```text
CIERRE_ENCARGO: <resumen breve en una línea>
```

Y, si necesita reabrir el encargo antes de lanzar trabajadores o PRs nuevos, escribe:

```text
REAPERTURA_ENCARGO: <motivo opcional>
```

Timbre extrae la declaración más reciente en `timbre/transcripts.py` durante la lectura
`ao session get <orch_id> --transcript 60 --cap 400 --json` que ya realiza cada tick, la
guarda en `SessionSnapshot.closure` dentro de `Foto` y el detector puro `detect()` decide
el estado del proyecto.

**Forma B (descartada): subcomando nuevo `timbre close <proyecto> --note "<resumen>"`.**
El coordinador ejecutaría `python -m timbre close ...` escribiendo un archivo
`closures.json` en `state_dir` bajo `OsLock`.

| Criterio | Forma A (transcript del coordinador) | Forma B (`timbre close` CLI) |
| --- | --- | --- |
| Portabilidad en 3 máquinas | Total. Idéntica en macOS, Windows y cualquier harness. | Mala. `timbre` no está en `PATH`, `/usr/bin/python3` es 3.9.6 y la ruta de producción cambia en cada máquina. |
| Compatibilidad con sandboxes | Total. Solo requiere responder en el chat del coordinador. | Frágil. Un harness confinado al repo del proyecto no puede escribir en `~/.local/state/timbre` ni `%LOCALAPPDATA%\timbre`. |
| Dueño único de la verdad | `Foto` contiene la señal; `detect(foto)` sigue siendo puro y `timbre detect --foto` reproduce la decisión. | Divide la verdad entre AO y un archivo local en `state_dir`. |
| Contención de lock | Cero. No toca `timbre.tick.lock`. | Compite con el tick cada 60 s (`busy`). |
| Invariante CLI-only (`AGENTS.md`) | 100 % CLI público de AO (`ao session get`). Cero tablas nuevas en `ao.db`. | Cumple CLI-only, pero añade otro escritor al `state_dir`. |
| Coste por tick normal | 0 lecturas nuevas a AO. | 0 lecturas a AO, 1 lectura adicional de disco por tick. |

La Forma A gana en todos los ejes operativos y de arquitectura: cada dato tiene un solo
dueño (`Foto` para lo observado, `Ledger.marks` para la entrega), el coordinador solo tiene
una forma universal de declarar el cierre y los llamadores de `detect()` no necesitan
ningún parámetro adicional. Las demás alternativas descartadas (`ao artifact add`,
`ao session rename`, autocierre sin señal, heurística sobre trabajadores ociosos) quedan
en el apéndice B.

### 2.2 Contrato de la señal y extracción en la frontera

**Tipos en `timbre/models.py`.**

```python
ClosureKind = Literal["closed", "reopened"]
VALID_CLOSURE_KINDS: frozenset[str] = frozenset(get_args(ClosureKind))


@dataclass(frozen=True, slots=True)
class ClosureSignal(JsonModel):
    """Explicit closure or reopen declaration read from the orchestrator's transcript."""

    id: str
    kind: ClosureKind
    declared_at: datetime
    summary: str

    _fields = (
        ("id", text()),
        ("kind", choice(VALID_CLOSURE_KINDS)),
        ("declared_at", _MOMENT),
        ("summary", text()),
    )
```

En `SessionSnapshot` se añade al final `closure: ClosureSignal | None = None`, con entrada
final en `_fields`: `("closure", nested(ClosureSignal, early=True))`. Como
`codec.nested()` ya tiene `missing=None`, cualquier `Foto` vieja sin la clave `closure`
carga como `None`, `SCHEMA_VERSION` sigue en `1` y **`timbre/codec.py` no cambia**.

**Constantes y reglas de parseo en `timbre/transcripts.py`.**

- Marcadores: `CLOSURE_MARKER = "CIERRE_ENCARGO:"` y
  `REOPEN_MARKER = "REAPERTURA_ENCARGO:"`. Ninguno contiene `"[TIMBRE]"` (respeta
  `TestOneSourcePerNoticeFact`).
- Detección de recorte: `_OMISSION_RE = re.compile(r"\[\.\.\.\s+\d+\s+chars omitted\b")`
  (cubre el formato de AO 0.15.3 y el de AO 0.15.9 medido en 0.4).
- Solo se analiza cuando `session.role == "orchestrator"`. Para sesiones `worker`,
  `TranscriptRead.closure` es siempre `None`.
- Requisitos de una entrada válida del transcript:
  1. `transcript` es un objeto con `entries` tipo lista y
     `transcript.get("order", "oldest_first") == "oldest_first"`. Si no, devuelve `None`.
  2. La entrada tiene `role == "assistant"`, `kind == "message"` y
     `item.get("streaming") is not True`. Así nunca se lee un aviso `[TIMBRE]`, una
     petición del usuario, una actividad de herramienta ni un mensaje a medio escribir.
  3. La entrada no pertenece al turno abierto (`open_turn is None or item.get("turnId") != open_turn.id`),
     para esperar a que el turno de cierre termine completo.
- Requisitos de una línea de declaración dentro de `text`:
  1. Se recorren `text.splitlines()` manteniendo `in_fence` (cambia al ver una línea cuyo
     `lstrip()` empieza por ```` ``` ```` o `~~~`). Toda línea dentro de un bloque de código
     se ignora.
  2. Solo cuentan líneas en columna 0 que empiecen exactamente por `CIERRE_ENCARGO:` o
     `REAPERTURA_ENCARGO:`. Esto descarta menciones en prosa, viñetas (`- ...`), citas
     (`> ...`), texto con negritas (`**...**`) y código inline (`` `...` ``).
  3. Si un mismo mensaje contiene más de una línea válida, gana la última.
- **Manejo de truncamiento (`--cap 400`).**
  - Como la regla pide escribir `CIERRE_ENCARGO: <resumen>` en la **primera línea**, su
    prefijo cae en los primeros 15 caracteres y sobrevive siempre bajo `--cap 400`.
  - Si la **última** línea de declaración visible en la ventana contiene `_OMISSION_RE`
    (por ejemplo, un resumen en primera línea de más de ~130 caracteres dentro de un
    mensaje mayor a 400 caracteres), `_read_transcript` hace una relectura con `--cap 0`
    (`TURN_TRANSCRIPT_FULL_CAP`, `counted=False`, igual que el reintento de error de cuota
    en líneas 432-451). Un cierre viejo truncado ya superado por una declaración posterior
    íntegra no dispara `--cap 0`.
  - Si la relectura `--cap 0` falla y la última declaración todavía contiene
    `_OMISSION_RE`, `_parse_closure` fija `latest = None` (falla abierto: David nunca
    recibe un Telegram con `[... N chars omitted ...]`; el siguiente tick reintenta).
  - Si la última línea de declaración no fue cortada por `_OMISSION_RE`, no se hace ninguna
    relectura adicional (**0 lecturas extra**).
- **Identificador y fecha del episodio.**
  - `declared_at = _entry_at(item)` (`createdAt` parseado a UTC).
  - `entry_id`: `item["id"]` (str no vacío sin `":"`), con respaldo `item["turnId"]` y
    luego `f"seq{seq}"` si `sequence` es entero.
  - Si una entrada que contiene una declaración válida no tiene fecha válida o no tiene
    `entry_id` válido, `_parse_closure` limpia `latest = None` (falla abierto: una
    reapertura posterior sin fecha anula un cierre previo, y una declaración posterior
    válida puede reemplazar una entrada vieja defectuosa).
- **Ventana ancha.** Si `_read_transcript` reintenta con ventana de 120 entradas (cuando
  faltaba `turns`), `closure` se extrae de la carga final también en la salida sin `turns`
  (línea 464).

Forma propuesta de `_parse_declaration_lines` y `_parse_closure` (no es código de este PR):

```python
CLOSURE_MARKER = "CIERRE_ENCARGO:"
REOPEN_MARKER = "REAPERTURA_ENCARGO:"
_OMISSION_RE = re.compile(r"\[\.\.\.\s+\d+\s+chars omitted\b")


def _parse_declaration_lines(text: str) -> tuple[ClosureKind, str, bool] | None:
    in_fence = False
    found: tuple[ClosureKind, str, bool] | None = None
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.startswith(CLOSURE_MARKER):
            body = line[len(CLOSURE_MARKER) :].strip()
            found = ("closed", body, bool(_OMISSION_RE.search(line)))
        elif line.startswith(REOPEN_MARKER):
            body = line[len(REOPEN_MARKER) :].strip()
            found = ("reopened", body, bool(_OMISSION_RE.search(line)))
    return found


def _parse_closure(payload: Any, open_turn: TurnSnapshot | None) -> ClosureSignal | None:
    transcript = payload.get("transcript") if isinstance(payload, Mapping) else None
    entries = transcript.get("entries") if isinstance(transcript, Mapping) else None
    if not isinstance(entries, list) or transcript.get("order", "oldest_first") != "oldest_first":
        return None
    latest: ClosureSignal | None = None
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        if item.get("role") != "assistant" or item.get("kind") != "message":
            continue
        if item.get("streaming") is True:
            continue
        if open_turn is not None and item.get("turnId") == open_turn.id:
            continue
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            continue
        parsed = _parse_declaration_lines(raw_text)
        if parsed is None:
            continue
        kind, summary, truncated = parsed
        declared_at = _entry_at(item)
        entry_id = _entry_id(item)
        if truncated or declared_at is None or entry_id is None:
            latest = None
            continue
        latest = ClosureSignal(id=entry_id, kind=kind, declared_at=declared_at, summary=summary)
    return latest
```

**Cambios en `timbre/lector.py` y `timbre/reports.py`.**

- `timbre/lector.py::_transcripts` copia `closure=transcript_read.closure` en el `replace`.
- **`timbre/reports.py` no cambia.** Sigue abriendo `ao.db` en `mode=ro` para los reportes
  pendientes de trabajadores y poblando `foto.pending_reports` y `foto.reports_error`.

### 2.3 Regla exacta de proyecto cerrado, reapertura e interacciones

**Definición de proyecto cerrado (`_project_closure(p, t)` en `timbre/detector.py`).**
Un proyecto `p` está cerrado en este tick (`ClosureSignal` devuelto; en caso contrario
`None`) si y solo si se cumplen **las ocho condiciones**:

1. Su coordinador está vivo (`not p.orch.is_terminated`).
2. `p.orch.closure` existe y `p.orch.closure.kind == "closed"`.
3. `p.orch.closure.declared_at <= p.captured_at` (protege contra reloj atrasado o cierre
   escrito en mitad de `read_foto`, que entra limpio en el siguiente tick).
4. Los reportes de AO se pudieron leer (`t.foto.reports_error is None`). Si falló `ao.db`,
   el proyecto falla abierto y se comporta exactamente como hoy.
5. Los PRs del proyecto se pudieron leer (`not _prs_unreadable(t.foto, p.id)`): ni hay
   hueco `GapScope.PRS` para `p.id`, ni el `github_repo` del proyecto (en minúsculas) está
   en `t.foto.failed_gh_repos`. Si falló `gh pr list` o alcanzó `GH_PR_LIST_LIMIT`, el
   proyecto falla abierto.
6. Ningún PR propio está abierto (`not any(num in p.owned_prs for num in p.open_prs)`).
   PRs ajenos en un repositorio compartido no impiden cerrar.
7. Ninguna sesión viva que no sea el coordinador (`s.role != "orchestrator"` y
   `not s.is_terminated`) tiene actividad pendiente o movimiento posterior a `declared_at`:
   - `s.activity not in ("idle", "exited")` (cualquier `active`, `waiting_input` o `unknown`
     mantiene el proyecto abierto);
   - `s.open_turn is not None`;
   - `known is not None and s.id not in known` (trabajador nuevo respecto a `t.baseline`,
     incluso con ligero desfase de reloj);
   - `s.last_activity_at > declared_at` o `s.updated_at > declared_at`;
   - `s.progress is not None and s.progress.last_entry_at > declared_at`;
   - `s.last_turn is not None` y `s.last_turn.started_at > declared_at` o
     `(s.last_turn.completed_at or s.last_turn.started_at) > declared_at`.
8. Ningún reporte pendiente en `t.foto.pending_reports` de un trabajador del proyecto
   (vivo o terminado) quedó sin ver o es posterior al cierre:
   - `report.created_at > declared_at` (un trabajador reportó después del cierre), o
   - el reporte entra en `_unseen_reports([report], _coordinator_seen_at(p.orch), p.captured_at)`
     (un trabajador reportó mientras el turno de cierre del coordinador ya corría, así que
     el coordinador nunca vio ese reporte).

**Por qué las sesiones terminadas no invalidan el cierre (salvo por reporte posterior).**
Como se midió en la sección 0.2, `ao session kill <worker>` actualiza `lastActivityAt` y
`updatedAt` del trabajador terminado al instante del kill. Si el coordinador declara
`CIERRE_ENCARGO:` y 5 segundos después mata un trabajador residual, ese kill es limpieza,
no trabajo nuevo. En cambio, un trabajador que emite `ao report` justo antes de morir sí
deja un registro en `pending_reports` que reabre el proyecto y entrega su `F8_worker_report`.

**Reapertura automática y episodios múltiples.**
Cualquiera de estos eventos hace que `_project_closure` devuelva `None` de inmediato y
reestablece todas las reglas actuales (`_RULES`):

- Aparece un trabajador vivo nuevo (por `baseline` o por `last_activity_at > declared_at`).
- Se abre un PR propio del proyecto.
- Un trabajador vivo residual pasa a `active`/`waiting_input`/`unknown`, abre un turno,
  escribe una entrada en su transcript o mueve `last_activity_at`/`updated_at` tras
  `declared_at`.
- Un trabajador (vivo o terminado) escribe un reporte en `ao.db` tras `declared_at` o sin
  ver por el coordinador.
- El coordinador escribe `REAPERTURA_ENCARGO:` en un mensaje posterior (`closure.kind == "reopened"`).
- Falla la lectura de `ao.db` o de `gh pr list` (reapertura temporal segura hasta volver a
  leer limpio).

Cuando un proyecto reabierto vuelve a cerrar en un segundo encargo, el coordinador escribe
un nuevo mensaje con `CIERRE_ENCARGO: <resumen 2>`. Ese mensaje tiene un nuevo `id`
(`id-2 != id-1`), que produce la llave nueva `f11:<pid>:<orch>:<id-2>` y entrega **un**
nuevo Telegram a David sin tocar la marca del primer cierre.

Un aviso de `timbre rules sync` al coordinador (o una charla breve en el chat sin mover
trabajadores ni abrir PRs) no mueve ninguna sesión trabajadora ni cambia el `closure`, así
que **no reabre en falso** un proyecto cerrado.

**Despacho en `detect()` (`timbre/detector.py`).**

```python
for project in project_index.values():
    flagged: set[str] = set()
    if project.orch.is_terminated:
        rules: Sequence[_Rule] = (_f4,)
    elif (closure := _project_closure(project, tick)) is not None:
        tick.closures[project.id] = closure
        rules = (_f11,)
    else:
        rules = _RULES
    for rule in rules:
        emitted.extend(rule(project, tick, flagged))
```

En `_remembered_cuts` se añade una guarda: si `memo.project_id in t.closures` y
`memo.cut_at <= t.closures[memo.project_id].declared_at`, el corte previo al cierre no se
reproduce sobre el proyecto ya cerrado.

**Interacción explícita con cada tipo de hecho y mecanismo de Timbre:**

| Hecho o mecanismo | Qué pasa cuando el proyecto está cerrado | Por qué |
| --- | --- | --- |
| `F5_stalled_2h` | **No suena** (ni a David ni al coordinador). | Objetivo principal: el proyecto cerró explícitamente. |
| `F11_project_closed` | **Suena una vez** a David por episodio (`f11:<pid>:<orch>:<entry_id>`), con marca `sticky=True`. | Avisa del cierre con el resumen sin repetirse nunca tras la poda de 7 días. |
| `F1_worker_idle` | **No suena.** | Todo trabajador vivo residual estaba quieto antes de `declared_at`; también evita un F1 por un `f1_anchor` viejo previo al cierre. |
| `F2_pr_approved` | Imposible mientras esté cerrado. | Requiere PR abierto; cualquier PR propio abierto reabre el proyecto. |
| `F2_ci_done` | Imposible mientras esté cerrado. | Requiere PR propio abierto. |
| `F3_review_cancelled` | Imposible mientras esté cerrado. | Requiere PR abierto coincidente; las revisiones añaden el PR a `owned_prs`, que reabre el proyecto. |
| `F3_review_stalled` | Imposible mientras esté cerrado. | Igual que F3a. |
| `F4_orch_terminated` | No aplica con coordinador vivo. Si el coordinador muere después: con todos los trabajadores matados `has_pending_work` es `False` y F4 calla; si quedó un trabajador vivo sin matar y el coordinador murió, F4 avisa a David (fail-open seguro). | `_transcripts` no lee sesiones terminadas; la regla de cierre exige matar trabajadores antes de cerrar. |
| `F6_worker_hung` | Imposible mientras esté cerrado. | Requiere `active` o `open_turn`, condiciones que mantienen el proyecto abierto. |
| `F7_turn_cut` | Cortes previos (`cut_at <= declared_at`) se suprimen, incluidos los de `_remembered_cuts`. Un corte posterior reabre el proyecto y suena normal. | Un corte ya ocurrido antes de que el coordinador cerrara el encargo no debe despertarlo después. |
| `F8_worker_report` | Imposible que se pierda. | Cualquier reporte sin ver (incluso creado durante el turno de cierre) o posterior a `declared_at` impide el cierre y deja sonar F8 normal. |
| `F9_worker_new` | Imposible que se suprima. | Un trabajador nuevo no está en `baseline` y/o se mueve tras `declared_at`, reabriendo el proyecto y dejando sonar F9. |
| `F10_worker_dead` | Muertes previas al cierre se suprimen. Una muerte posterior reabre el proyecto y suena normal. | Evita despertar al coordinador por un trabajador caído previo que decidió cerrar. |
| `Q_quota_back` y `quota_wait` | El turno completado en el que el coordinador escribe `CIERRE_ENCARGO:` es un turno sano en `_quota_timeline` y cierra cualquier `quota_wait` previo en ese mismo tick. Si un turno posterior del coordinador fallara por cuota, `retain` retiene hechos no-F4 en `suppressed_quota_wait` y la cola reintenta `F11` en `EARLY`. | Comportamiento nativo de `quota.step` (`_close_on_healthy_turn`), sin reglas duplicadas fuera de `KINDS`. |
| `unreadable` (`PROJECT` gap) | El proyecto queda fuera de `View.processed`; ni se cierra ni suena F5 ni F11. A los 10 min ciego suena el Telegram `project_unreadable`. | `View.of` sigue siendo la única puerta de lectura completa. |
| `silence` (`silence.json`) | `retain` retiene `F11_project_closed` con `suppressed_silenced` hasta `timbre silence rm <pid>`. Si ya estaba en cola de reintentos y se silencia el proyecto, `AlertQueue.due` lo descarta con `david_alert_dropped_silenced`. | Misma semántica que `F4_orch_terminated` y el resto de alertas a David. |
| `nonstandard` (`waiting_input` / `unknown`) | En un trabajador vivo: mantiene el proyecto abierto y suena el aviso normal. En el coordinador: `F11_project_closed` va a `david`, así que no queda retenido por `HoldReason.NONSTANDARD`. | `nonstandard` solo retiene hechos con `target == "orchestrator"` (`decide.py:199`). |
| `Attention` (racha y escalada) | `F11_project_closed` va a David (`DavidAlert`), nunca toca `Attention.note_sent` ni la racha; el turno completado de cierre confirma cualquier `wake_check` pendiente y pone la racha a 0. | `delivery.py` solo cuenta racha en `PlannedNotice`. |

### 2.4 Fila de `KINDS`, llave, texto en español, marca `sticky`, reglas y `AGENTS.md`

**Columna `sticky` y fila nueva en `KINDS` (`timbre/models.py`).**

`KindSpec` gana `sticky: bool = False` (y `_level` acepta `sticky: bool = False`), con valor
`False` en las 13 filas existentes y `True` únicamente en `F11_project_closed`:

| Campo | Valor | Por qué |
| --- | --- | --- |
| `kind` | `"F11_project_closed"` | Sigue la numeración correlativa de `FactKind`. |
| `targets` | `frozenset({"david"})` | Solo avisa a David por Telegram. |
| `edge` | `"level"` | Se deriva de cada Foto mientras siga cerrado; no necesita borde ni memo. |
| `keeps_edge_on` | `frozenset()` | No hay borde que conservar. |
| `counts_toward_streak` | `True` | Igual que `F4_orch_terminated` (nunca se envía al coordinador; conserva `Q_quota_back` como única excepción en `test_kinds.py`). |
| `covers_reports` | `False` | Nunca absorbe F8. |
| `covers_idle` | `False` | No responde a un F1 en `sent_keys`. |
| `groups_with` | `frozenset()` | Va solo. |
| `sticky` | `True` | **Obligatorio:** un proyecto cerrado puede seguir quieto más de 7 días con el mismo mensaje de cierre en la ventana del coordinador. Sin `sticky=True`, `Marks.prune` (TTL 7 días) borraría la marca en el día 8 y repetiría el Telegram cada semana. |

Consumo único de `sticky`:

- `timbre/decide.py::_notices_for` pasa `sticky=KINDS[notice.lead.kind].sticky` al crear
  `DavidAlert`.
- `timbre/ledger.py::QueuedAlert.from_dict` calcula
  `sticky = kind in ("waiting_input_activity", "unknown_activity") or (isinstance(kind, str) and kind in KINDS and KINDS[kind].sticky)`.
  Así, un Telegram `F11_project_closed` que falle y sobreviva en `pending_david_alerts`
  entre reinicios conserva `sticky=True` al entregarse en `retry_alerts` sin cambiar el
  formato JSON de `QueuedAlert.to_dict`.
- `timbre/delivery.py` no necesita cambios: `say_once` y `retry_alerts` ya pasan
  `sticky=alert.sticky` a `ledger.record_david_alert` y `Marks.prune` ya preserva toda
  marca con `mark.sticky == True`.

**Llave (`timbre/keys.py`).**

```python
def f11(project_id: str, orch_id: str, entry_id: str) -> str:
    """A project explicitly closed by its coordinator, keyed by the closing message."""
    return f"f11:{project_id}:{orch_id}:{entry_id}"
```

Ningún formato de llave existente cambia.

**Texto en español (`timbre/texts.py`).**

- `MAX_CLOSURE_SUMMARY_LEN = 500`.
- `f11_summary(summary: str) -> str`: normaliza espacios (`" ".join(summary.split())`); si
  queda vacío devuelve `"Sin resumen."`; si supera `MAX_CLOSURE_SUMMARY_LEN` recorta a
  `MAX_CLOSURE_SUMMARY_LEN - 3` y añade `"..."`.
- Rama en `david_hecho_message(hecho, machine)`:

```python
if hecho.kind == "F11_project_closed":
    return (
        f"Timbre en {friendly}, proyecto {pid}.\n"
        "Encargo cerrado.\n"
        f"Resumen: {hecho.summary}"
    )
```

Ejemplo real neutralizado:

```text
Timbre en MacBook Pro, proyecto proj-caso.
Encargo cerrado.
Resumen: 18 PRs integrados en main, auditoría final aprobada, 0 PRs abiertos y sesiones limpiadas.
```

Con resumen vacío:

```text
Timbre en MacBook Pro, proyecto proj-caso.
Encargo cerrado.
Resumen: Sin resumen.
```

**Reglas sincronizadas (`rules/orchestrator.md`).**
Se añade la sección `## Cierre de encargo y limpieza` al final del archivo (sin rayas
tipográficas ni comillas curvas, para cumplir `tests/test_rules.py:279-282`):

```markdown
## Cierre de encargo y limpieza

- En cuanto integres el PR de un trabajador (o cierres su PR sin integrar), cierra su sesion con `ao session kill <id>`.
- Al terminar una sesion de revision o auditoria (aunque no tenga PR), cierrala con `ao session kill <id>`.
- Al cerrar el encargo completo, ejecuta estos pasos en orden:
  1. Cierra todos los trabajadores restantes del proyecto con `ao session kill <id>` y comprueba que no queden PRs propios abiertos.
  2. Limpia las sesiones terminadas y worktrees del proyecto con `ao session cleanup -p <proyecto> -y`.
  3. Declara el cierre explicito en la primera linea de tu mensaje final (en texto plano, columna 0, sin negritas, sin vineta ni bloque de codigo):
     `CIERRE_ENCARGO: <resumen breve para David en una linea>`
     (si necesitas mas detalle, escribelo en lineas siguientes). No cierres tu propia sesion de coordinador: dejala en espera para que Timbre lea el cierre y envie el Telegram a David.
- Mientras el encargo siga cerrado y sin actividad posterior, Timbre no enviara `F5_stalled_2h`. Cualquier trabajador nuevo, PR propio abierto, movimiento o reporte de un trabajador reabre el proyecto automaticamente. Si necesitas reabrirlo antes de lanzar trabajo nuevo, escribe en la primera linea de tu mensaje `REAPERTURA_ENCARGO: <motivo>`.
```

`timbre rules sync` reemplaza solo el bloque entre `<!-- TIMBRE-RULES:BEGIN -->` y
`<!-- TIMBRE-RULES:END -->`, así que conserva intacta cualquier regla manual previa (como
los 1759 caracteres de `proj-caso`).

**Fila nueva de `AGENTS.md` (se añade solo en el PR de código).**

```text
| A project whose live coordinator declared explicit closure (`CIERRE_ENCARGO:`) with readable PRs and reports, zero owned open PRs and no later worker activity or report stops emitting F5 and sends one sticky Telegram to David per closure episode; any new worker, PR, worker move/report or `REAPERTURA_ENCARGO:` reopens it | `ClosureSignal`, `F11_project_closed` and `KindSpec.sticky` in `timbre/models.py`, `_parse_closure` in `timbre/transcripts.py`, `_project_closure` and `_f11` in `timbre/detector.py`, `f11` in `timbre/keys.py`, `f11_summary` in `timbre/texts.py`; `tests/test_timbre_closure.py::TestTheClosedProjectOf20261206::test_a_declared_closure_stops_f5_and_sends_one_sticky_telegram`, `tests/test_timbre_closure.py::TestTheClosedProjectOf20261206::test_new_work_reopens_and_a_second_closure_sends_a_second_telegram`, `tests/test_detector_closure.py::TestProjectClosure::test_unreadable_reports_or_prs_keep_the_project_open` |
```

### 2.5 Impacto en `state.json`, códec, `redact_state.py`, `test_architecture.py` y red de reproducción

- **`state.json`.** No cambia `STATE_VERSION` (sigue en 2). La única entrada nueva en disco
  es una marca `f11:<pid>:<orch>:<entry_id>` dentro de `sent_keys` con `sticky: true`. Un
  estado previo carga sin cambios. En una reversión a un build anterior sin F11, la marca
  `f11:` con `sticky: true` se conserva opaca e inerte y no rompe `Ledger.load`.
- **Códec de `Foto`.** `SCHEMA_VERSION` sigue en 1. Una `Foto` guardada sin `closure` carga
  con `closure=None`. Un `closure` con `kind` fuera de `("closed", "reopened")` o tipo
  inválido lanza `ValueError` con el nombre del campo (`timbre detect --foto` responde
  `input_error`).
- **`tools/redact_state.py`.**
  - `KEY_LAYOUT["f11"] = (None, "proj", "sess", "id")`.
  - `ID_KIND_BY_PARENT["closure"] = "id"`.
  - `Redactor.key` incluye `"id"` en `("proj", "turn", "rpt", "run", "sha", "id")`.
  - `ENUM_VALUES` añade `"F11_project_closed"`, `"closed"`, `"reopened"`.
  - `FIELD_NAMES` añade `"closure"`, `"declared_at"`, `"sticky"`.
  - `"summary"` ya está en `TEXT_FIELDS`, por lo que `ClosureSignal.summary` se redacta
    automáticamente a `"<redactado>"`.
- **`tests/test_architecture.py`.** Se añade `"f11:"` en `KEY_PREFIXES` (en sitio, 994
  líneas). Toda lectura de `sticky` pasa por `KINDS` (cumple `TestOneSourcePerKind`).
  Ninguna función nueva de `timbre/detector.py` supera 80 líneas (cumple
  `TestTheDetectorStaysOneFunctionPerRule`).
- **Red de reproducción (`tools/replay_diff.py` y `tests/replay/golden/`).**
  Predicción: **0 diferencias en las 500 semillas y en las 60 semillas doradas**, sin
  `expected_diff` ni regrabación de dorados. Razón verificada en `tests/replay/harness.py:88-93`:
  la operación `entry` escribe únicamente `summary` (`"paso N"`) y nunca escribe `text` ni
  `CIERRE_ENCARGO:`. En el PR de código se agrega una prueba de alambre
  `TestTheReplayWorldNeverDeclaresClosure` en `tests/test_replay_golden.py` (como la de F10)
  y se ejecuta la compuerta de 500 semillas contra `e6b79a7`.

## 3. Matriz de fallos

### 3.1 Nivel de medición de cada condición y por qué

| Condición | Nivel | Por qué |
| --- | --- | --- |
| Declaración `CIERRE_ENCARGO:` o `REAPERTURA_ENCARGO:` | Mensaje (`entry_id`) dentro del coordinador | Cada mensaje de cierre define un episodio irrepetible; su `id` va en la llave `f11:` para que un segundo cierre sí mande un segundo Telegram. |
| Texto de cierre truncado o en curso (`streaming` / `open_turn`) | Entrada del transcript del coordinador | Evita enviar resúmenes a medias o con `[... N chars omitted ...]`. |
| Cero PRs propios abiertos y PRs legibles | Proyecto (`owned_prs` y `open_prs`, `failed_gh_repos`, `GapScope.PRS`) | Un PR pertenece al proyecto (o se filtra por `owned_prs` en repos compartidos). |
| Sin reportes pendientes posteriores ni sin ver, y `ao.db` legible | Proyecto + trabajador (`pending_reports`, `reports_error`) | Un trabajador puede reportar sin mover turnos; si `ao.db` no se lee, el proyecto no puede declararse cerrado. |
| Sin movimiento ni actividad de trabajadores tras `declared_at` | Sesión trabajadora viva | Cada trabajador tiene su reloj (`last_activity_at`, `updated_at`, `progress`, `last_turn`, `open_turn`, `activity`). |
| Deduplicación del Telegram de cierre y retención ante silencio | Episodio (`fact_key` con `sticky=True`) y proyecto (`silence.json`) | Un episodio suena una vez aunque el proyecto quede cerrado semanas; el silencio es por proyecto. |
| Lectura fallida de AO | Ítem (`GapScope.PROJECT`) o global (parada del tick) | Mismo aislamiento actual: un proyecto no leído no se procesa ni cambia su estado. |

### 3.2 Frontera 1: Lectura SQLite de reportes (`timbre/reports.py`, `mode=ro`)

| Fallo o condición | Qué pasa | Prueba (entrada pública) |
| --- | --- | --- |
| `ao.db` bloqueada (`database is locked`), timeout (>3 s), corrupta o sin tabla `reports` | `_read_pending_reports` devuelve `((), error)` y el tick sigue con `reports_unreadable`. `_project_closure` ve `reports_error is not None` y devuelve `None`: **el proyecto queda abierto** (F5 sigue como hoy, F11 no suena). | `read_foto` + `run_tick`: `test_unreadable_reports_keep_the_project_open_and_do_not_send_f11` |
| `ao.db` ausente o `dataDir` vacío | `((), None)`: sin reportes y sin error. El cierre se evalúa con el resto de condiciones. | `read_foto`: `TestThePendingReportsRead::test_a_missing_database_is_not_an_error` |
| Reporte de trabajador posterior a `declared_at` o sin ver durante el turno de cierre | `_project_closure` devuelve `None`: el proyecto reabre/sigue abierto y `_f8` entrega `F8_worker_report`. | `detect` + `run_tick`: `test_a_worker_report_during_or_after_closing_turn_keeps_project_open_and_fires_f8` |
| Fila de `reports` malformada (fecha ilegible o tipo inválido) | `_parse_report_row` la descarta. Límite heredado de `reports.py` (anotado en sección 6 como P2). | `TestThePendingReportsRead` |
| Apertura de `ao.db` | Sigue estrictamente `mode=ro`; nunca escribe en `ao.db` ni crea archivos WAL/SHM. | `read_foto`: `TestThePendingReportsRead::test_the_read_never_writes_to_ao` |

### 3.3 Frontera 2: Lectura CLI global de AO (`ao status`, `ao project ls`, `ao session ls`)

| Fallo o condición | Qué pasa | Prueba (entrada pública) |
| --- | --- | --- |
| Timeout (124), 429/5xx, daemon apagado o binario ausente | `DaemonOffline`. El tick termina en `daemon_offline`, no marca ni envía nada. Al volver AO, el cierre o la reapertura se evalúan íntegros. | `run_tick`: `test_closure_waits_cleanly_when_daemon_is_offline` |
| 401/403 o permiso rechazado en lectura global | `REJECTED` en lectura global devuelve `DaemonOffline` (`ao.py:213`). Nada se marca como perdido ni cerrado. | `TestOneClassification`, `run_tick`: `test_closure_waits_cleanly_when_daemon_is_offline` |
| Respuesta vacía, JSON roto o falta `state`/`projects`/`data` | `CliContractError` con un Telegram por plantilla. Nada se marca ni se envía F11. | `TestOneClassification` |
| Ítem corrupto en `ao session ls` | Hueco `GapScope.PROJECT`: ese proyecto queda fuera de `View.processed` y se congela este tick; los demás proyectos siguen. | `TestTickIsolation` |
| Rol desconocido en `ao session ls` | Se ignora como `UnknownRole` (`GapScope.ITEM`); el proyecto sigue leyéndose. | `TestTickIsolation::test_unknown_role_is_ignored_and_both_projects_are_read` |

### 3.4 Frontera 3: Lectura CLI por sesión (`ao session get --transcript`, 60/120 y `--cap 0`)

| Fallo o condición | Qué pasa | Prueba (entrada pública) |
| --- | --- | --- |
| Timeout, 429/5xx en `ao session get` del coordinador o de un trabajador | `TRANSIENT` deja un hueco `GapScope.PROJECT`. El proyecto queda sin procesar ese tick; al tercer ítem transitorio el tick para como `daemon_offline`. A los 10 min ciego suena `project_unreadable`. | `run_tick`: `test_a_failed_orchestrator_transcript_read_skips_the_project` |
| 401/403 en `ao session get` | `REJECTED` deja un hueco `GapScope.PROJECT`, sin marcar nada perdido. | `run_tick`: `test_a_failed_orchestrator_transcript_read_skips_the_project` |
| «not found» en `ao session get` | `MISSING` deja un hueco `GapScope.PROJECT`. | `TestTickIsolation::test_a_vanished_worker_skips_only_its_project` |
| Sin objeto `transcript` | `CONTRACT` deja un hueco `GapScope.PROJECT` y un Telegram por plantilla. | `TestTickIsolation` |
| Sesión sin transcript durable («no durable transcript» / «terminal ui») | `_read_transcript` devuelve `None` y `closure` queda `None`. Falla abierto (comportamiento de hoy). | `read_foto`: `test_no_durable_transcript_leaves_closure_none` |
| Falta `entries`, no es lista u `order != "oldest_first"` | `_parse_closure` devuelve `None` (falla abierto). | `read_foto`: `test_invalid_entries_or_order_leaves_closure_none` |
| Entrada de declaración sin `createdAt` válido o sin `id`/`turnId`/`sequence` (o con `":"` en id) | `_parse_closure` devuelve `None` (falla abierto; nunca salta una reapertura sin fecha). | `read_foto`: `test_undated_or_unidentified_declaration_fails_open` |
| Entrada con `streaming: true` o del `open_turn` en curso | Se ignora hasta que el turno termine; evita enviar un resumen incompleto. | `read_foto`: `test_streaming_or_open_turn_closure_waits_for_completion` |
| Mensaje largo recortado por `--cap 400` donde la línea `CIERRE_ENCARGO:` sí fue cortada (`_OMISSION_RE`) | `_read_transcript` relee una vez con `--cap 0` (`counted=False`) y recupera el resumen completo. Si `--cap 0` falla (timeout/5xx/401/contrato), devuelve `closure=None` (falla abierto, nunca envía `[... chars omitted ...]`) y reintenta en el siguiente tick. | `read_foto` + `run_tick`: `test_truncated_closure_line_rereads_uncapped_and_fails_open_on_error` |
| Mensaje largo recortado por `--cap 400` cuya primera línea `CIERRE_ENCARGO:` está completa | No dispara `--cap 0`: **0 lecturas extra** y resumen íntegro. | `read_foto`: `test_short_first_line_closure_in_long_message_needs_no_uncapped_reread` |
| Marcador dentro de bloque de código, viñeta, cita, negritas o mensaje `user` | Ignorado por `_parse_closure`: `closure=None`. | `read_foto`: `test_markers_in_code_fences_quotes_or_user_messages_are_ignored` |
| Falta `turns` en ventana 60 y se reintenta ventana 120 | `_parse_closure` lee la carga final de la ventana más ancha incluso si `turns` sigue ausente. | `read_foto`: `test_closure_is_read_from_the_widest_window` |

### 3.5 Frontera 4: Lectura GitHub (`gh pr list`)

| Fallo o condición | Qué pasa | Prueba (entrada pública) |
| --- | --- | --- |
| Timeout, 429/500/502, 401/403 o `gh` ausente | El repo entra en `foto.failed_gh_repos`. `_prs_unreadable` devuelve `True` y `_project_closure` devuelve `None` (falla abierto: ni silencia F5 ni envía F11). | `run_tick`: `test_gh_failure_keeps_project_open_and_holds_closure` |
| Respuesta vacía o JSON inválido de `gh pr list` | `parse_gh_prs` / `GhClient` marca el repo en `failed_gh_repos` y falla abierto. | `read_foto` + `detect`: `test_unreadable_reports_or_prs_keep_the_project_open` |
| Respuesta alcanza `GH_PR_LIST_LIMIT` (200 PRs) | Tratado como fallo de lectura (`failed_gh_repos`) y falla abierto, nunca asume «0 PRs abiertos». | `TestTheGhPrListLimit`, `detect`: `test_unreadable_reports_or_prs_keep_the_project_open` |
| Repositorio compartido con otro proyecto | Solo PRs en `p.owned_prs` mantienen abierto a `p`; un PR abierto de otro proyecto en el mismo repo no bloquea el cierre de `p`. | `detect`: `test_unowned_pr_in_shared_repo_does_not_block_closure` |
| Proyecto local (`github_repo=None`) | No consulta `gh`; `failed_gh_repos` no le afecta y `open_prs` está vacío. | `detect`: `test_local_project_without_repo_can_close` |

### 3.6 Frontera 5: Persistencia `Ledger`/`state.json`, códec, poda, reloj y redacción

| Fallo o condición | Qué pasa | Prueba (entrada pública) |
| --- | --- | --- |
| Poda de 7 días (`Marks.prune`) o salto de reloj adelante >7 días | La marca `f11:` tiene `sticky=True`, por lo que **nunca se poda**. David no recibe un Telegram duplicado en el día 8 ni tras un salto de reloj. | `run_tick`: `test_closure_mark_is_sticky_and_survives_seven_day_prune` |
| Salto de reloj atrás (`declared_at > captured_at`) | `_project_closure` exige `declared_at <= captured_at`, así que espera sin marcar nada perdido hasta que el reloj alcance `declared_at`. | `detect`: `test_future_dated_closure_waits_for_clock` |
| `state.json` corrupto | `StateCorruptionError` devuelve `status="state_error"`, un Telegram por huella; no se evalúa cierre ni se duplican avisos. | `TestStateAndCli` |
| `state.json` versión 1 | Arranque en frío con aviso `remigrated_v1`; conserva `sent_keys` existentes y guarda versión 2 al escribir. | `TestTheV1StateOnDisk` |
| `Foto` guardada antes del cambio (sin campo `closure`) | `Foto.from_dict` carga `closure=None`; `timbre detect --foto` sigue funcionando igual. | `Foto.from_dict`: `test_a_saved_foto_without_closure_loads_as_none` |
| `Foto` con `closure.kind` inválido | `Foto.from_dict` lanza `ValueError` nombrando el campo `kind`. | `Foto.from_dict`: `test_an_invalid_closure_kind_is_refused_by_name` |
| Reversión a build anterior sin F11 | `state.json` con marca `f11:` (`sticky: true`) carga sin error en `e6b79a7` y queda inerte. | `Ledger.from_dict`: `test_state_with_sticky_f11_mark_round_trips_cleanly` |
| `tools/redact_state.py` sobre estado/Foto con `f11:` y `closure` | Redacta `summary` a `<redactado>`, alias `proj-N`, `sess-N`, `id-N`, conserva `sticky` y pasa `neutral_violations == []`. | `tests/test_fixtures_neutral.py`: `test_the_redactor_knows_the_f11_key_and_closure` |

### 3.7 Frontera 6: Entrega Telegram, cola de reintentos y cortes a mitad de tick

| Fallo o condición | Qué pasa | Prueba (entrada pública) |
| --- | --- | --- |
| Telegram falla en el tick de cierre (timeout SSH, 429/500 Telegram, sin red) | `say_once` encola `QueuedAlert(kind="F11_project_closed", sticky=True)` en `pending_david_alerts` y guarda `state.json`. En el siguiente tick (fase `AlertPhase.EARLY`, incluso si AO está caído), `retry_alerts` reintenta, marca `sent` con `sticky=True`, saca de la cola y hace checkpoint inmediato. | `run_tick`: `test_failed_closure_telegram_is_queued_retried_and_marked_sticky` |
| Corte del proceso justo antes de enviar Telegram (`precheck` checkpoint) | Nada se envió ni se marcó; el siguiente tick detecta `F11_project_closed` de nuevo y envía exactamente una vez. | `run_tick`: `test_a_declared_closure_stops_f5_and_sends_one_sticky_telegram` |
| Corte del proceso después de enviar Telegram y antes del checkpoint final | La marca no llegó a disco (límite heredado de Telegram sin idempotency-key en la API de Bot); `say_once` hace `checkpoint()` inmediatamente después de `record_david_alert` para reducir la ventana al mínimo. | `TestEveryRetriedAlertLeavesTheQueueAtOnce` |
| Corte del proceso entre dos alertas en cola | `retry_alerts` saca de la cola y hace `checkpoint()` después de cada alerta entregada, así que nunca repite la primera. | `TestEveryRetriedAlertLeavesTheQueueAtOnce` |
| Reinicio entre el primer cierre, una reapertura y un segundo cierre | La marca `f11:<pid>:<orch>:<id-1>` persiste en `state.json`; el segundo cierre usa `<id-2>`, envía un solo Telegram nuevo y deja ambas marcas `sticky`. | `run_tick`: `test_new_work_reopens_and_a_second_closure_sends_a_second_telegram` |

### 3.8 Frontera 7: Detector y piezas vecinas

| Pieza vecina | Qué pasa | Prueba (entrada pública) |
| --- | --- | --- |
| Proyecto sin cierre declarado (trabajador ocioso sin PR, caso `proj-caso` en `main`) | `_project_closure` es `None`; `F5_stalled_2h` suena a las 2 h igual que hoy. Nunca se adivina el cierre. | `run_tick`: `test_without_closure_signal_f5_still_fires_as_today` |
| Proyecto cerrado con trabajador residual ocioso | `F5_stalled_2h`, `F1_worker_idle`, `F7_turn_cut` y `F10_worker_dead` previos no suenan; solo se emite `F11_project_closed` una vez. | `run_tick`: `test_a_declared_closure_stops_f5_and_sends_one_sticky_telegram` |
| Trabajador nuevo, PR nuevo, trabajador que se mueve o `REAPERTURA_ENCARGO:` | Reabre el proyecto de inmediato; vuelven F1, F2, F3, F5, F6, F7, F8, F9, F10 normalmente. | `detect` + `run_tick`: `test_new_worker_pr_activity_or_reopen_marker_reopens_the_project` |
| `ao session kill` de trabajador residual después de declarar cierre | `is_terminated=True` no reabre el proyecto; el Telegram de cierre sigue saliendo. | `detect`: `test_killing_a_worker_after_closure_does_not_reopen_the_project` |
| `quota_wait` previo al cierre | El turno completado de cierre cierra `quota_wait` en `quota.step` en ese mismo tick y `F11_project_closed` sale sin bloqueo. | `run_tick`: `test_closing_turn_closes_prior_quota_wait_and_sends_closure_telegram` |
| Proyecto silenciado (`silence.json`) | `F11_project_closed` queda retenido con `suppressed_silenced`; al correr `timbre silence rm` sale una vez. | `run_tick`: `test_closure_in_silenced_project_waits_until_unsilenced` |
| Coordinador ocupado en `waiting_input` o trabajador en `waiting_input` | Si el trabajador está en `waiting_input`, el proyecto queda **abierto**. Si el coordinador está en `waiting_input`, `F11` (target `david`) sigue entregándose. | `detect`: `test_waiting_input_worker_keeps_project_open` |
| Cambio de modo: `timbre rules sync` despierta al coordinador cerrado | El turno de respuesta a `rules sync` no mueve trabajadores ni abre PRs ni escribe `REAPERTURA_ENCARGO:`, así que el proyecto sigue cerrado sin repetir F11 ni disparar F5. | `run_tick`: `test_rules_sync_turn_on_closed_coordinator_does_not_reopen_or_resend` |

### 3.9 Frontera 8: Modos de ejecución (`--dry-run`, `detect --state-dir`, `--only-project`)

| Modo | Qué pasa | Prueba (entrada pública) |
| --- | --- | --- |
| `run_tick(..., config=TickConfig(dry_run=True))` | Emite `dry_run_notify_david` con `kind="F11_project_closed"` y el texto en español; no envía Telegram ni escribe `state.json`. | `run_tick`: `test_dry_run_announces_closure_telegram_and_writes_nothing` |
| `timbre detect --foto <f> --state-dir <d> --json` | Reproduce exactamente el mismo `dry_run_notify_david` y la misma llave `f11:` que `tick --dry-run`, sin escribir nada ni llamar a AO. | `cli.main`: `test_detect_state_dir_reproduces_closure_dry_run_tick` |
| `timbre tick --only-project <otro>` | El proyecto cerrado fuera de `--only-project` queda fuera de `View.processed`: ni evalúa ni envía ni modifica marcas ni cola de reintentos. | `run_tick`: `test_closure_outside_only_project_is_untouched` |

### 3.10 Frontera 9: Sincronización de reglas (`timbre rules check` / `timbre rules sync`)

| Fallo o condición | Qué pasa | Prueba (entrada pública) |
| --- | --- | --- |
| Proyecto con regla manual previa a `<!-- TIMBRE-RULES:BEGIN -->` (como `proj-caso`) | `merge_managed_block` sustituye solo el bloque entre marcadores y conserva byte a byte el prefijo manual. | `sync_project_rules`: `test_sync_updates_closure_rules_preserving_manual_prefix_verbatim` |
| Timeout, 429/5xx o daemon apagado en `ao project set-config` | Devuelve `DaemonOffline` (código 2); no corrompe reglas. | `TestCheckAndSyncProjectRules::test_a_set_config_timeout_is_offline_not_contract` |
| 401/403 o contrato roto en `project get` / `set-config` | Devuelve `CliContractError` (código 3) o `DaemonOffline` según `AoClient.stop`; no sobreescribe reglas. | `TestCheckAndSyncProjectRules::test_check_project_rules_returns_daemon_offline_and_contract_error` |
| Falla `ao send` al notificar al coordinador vivo | La sincronización en AO se conserva y el fallo se reporta en `notify_errors`. | `TestLiveCoordinatorsHearNewRules::test_a_failed_notice_keeps_the_sync_and_is_reported` |

## 4. Secuencia TDD de implementación (PR de código, `timbre/cierre-encargo`)

### 4.1 Orden TDD (rojo antes que verde)

1. **Fixture neutral del caso real.** Crear `tests/fixtures/ao_0159_session_get_60_orch_closed.json`
   (copia recortada y redactada de `ao session get` del coordinador `proj-caso-1` en AO
   0.15.9 con la estructura real de turnos y mensajes del asistente, agregando el cierre
   `CIERRE_ENCARGO: <resumen>` para la variante cerrada y sin él para la variante abierta)
   y documentarla en `tests/fixtures/README.md`. Comprobar neutralidad con `is_neutral`.
2. **Pruebas en ROJO primero.** Escribir los cuatro archivos de pruebas nuevos sobre `main`
   y ejecutarlos para capturar la salida real fallando (se pega en el PR de código):
   - `tests/test_lector_closure.py` (entrada `read_foto`)
   - `tests/test_detector_closure.py` (entrada `detect`)
   - `tests/test_timbre_closure.py` (entrada `run_tick` y `cli.main`)
   - `tests/test_models_codec_closure.py` (entrada `Foto.from_dict` / `Ledger.from_dict`)
3. **Modelo y llaves.** Editar `timbre/models.py` (`ClosureKind`, `VALID_CLOSURE_KINDS`,
   `ClosureSignal`, `SessionSnapshot.closure`, `FactKind`, `KindSpec.sticky`, fila
   `F11_project_closed` en `KINDS`) y `timbre/keys.py` (`f11`).
4. **Frontera de lectura.** Editar `timbre/transcripts.py` (`CLOSURE_MARKER`,
   `REOPEN_MARKER`, `_OMISSION_RE`, `_parse_declaration_lines`, `_parse_closure`, relectura
   `--cap 0` solo cuando la línea de cierre está cortada) y `timbre/lector.py` (copiar
   `closure` en `_transcripts`).
5. **Detector, textos, decisión y persistencia.** Editar `timbre/texts.py` (`f11_summary`,
   `david_hecho_message`), `timbre/detector.py` (`_prs_unreadable`, `_worker_moved_after`,
   `_project_closure`, `_f11`, guarda en `_remembered_cuts`, despacho en `detect`),
   `timbre/decide.py` (`sticky=KINDS[notice.lead.kind].sticky` en `_notices_for`) y
   `timbre/ledger.py` (`sticky` desde `KINDS` en `QueuedAlert.from_dict`).
6. **Redactor, reglas, `AGENTS.md` y tablas de pruebas.**
   - Editar `tools/redact_state.py` (`KEY_LAYOUT`, `ID_KIND_BY_PARENT`, `Redactor.key`,
     `ENUM_VALUES`, `FIELD_NAMES`).
   - Editar `rules/orchestrator.md` (sección `## Cierre de encargo y limpieza`).
   - Editar `AGENTS.md` (fila nueva en «Rules and what enforces them»).
   - Editar en sitio `tests/test_models_codec.py` (líneas 423 y 452, 0 líneas nuevas) y
     `tests/test_architecture.py` (`"f11:"` en `KEY_PREFIXES`, 0 líneas nuevas).
   - Ampliar `tests/test_kinds.py` (14 filas y verificación de `sticky`),
     `tests/test_keys.py` (literal de `keys.f11` y parser en `_PARSERS`),
     `tests/test_lector.py` (par `ClosureKind` / `VALID_CLOSURE_KINDS`),
     `tests/test_rules.py` (tokens de `## Cierre de encargo y limpieza` + prueba de
     preservación de prefijo manual), `tests/test_fixtures_neutral.py`
     (`test_the_redactor_knows_the_f11_key_and_closure`), `tests/test_tick_isolation.py` y
     `tests/test_replay_golden.py` (`TestTheReplayWorldNeverDeclaresClosure`).
7. **Pruebas en VERDE y verificación completa.** Correr las cuatro suites nuevas, la suite
   completa, el replay de 500 semillas contra `e6b79a7` y `tools/medir_codigo.py`.

### 4.2 Listado de archivos del PR de código

**Editados:**

- [ ] `timbre/models.py`
- [ ] `timbre/transcripts.py`
- [ ] `timbre/lector.py`
- [ ] `timbre/keys.py`
- [ ] `timbre/texts.py`
- [ ] `timbre/detector.py`
- [ ] `timbre/decide.py`
- [ ] `timbre/ledger.py`
- [ ] `tools/redact_state.py`
- [ ] `rules/orchestrator.md`
- [ ] `AGENTS.md`
- [ ] `tests/fixtures/README.md`
- [ ] `tests/test_models_codec.py` (en sitio, 1000 líneas)
- [ ] `tests/test_architecture.py` (en sitio, 994 líneas)
- [ ] `tests/test_kinds.py`
- [ ] `tests/test_keys.py`
- [ ] `tests/test_lector.py`
- [ ] `tests/test_rules.py`
- [ ] `tests/test_fixtures_neutral.py`
- [ ] `tests/test_tick_isolation.py`
- [ ] `tests/test_replay_golden.py`

**Creados:**

- [ ] `tests/fixtures/ao_0159_session_get_60_orch_closed.json`
- [ ] `tests/test_lector_closure.py`
- [ ] `tests/test_detector_closure.py`
- [ ] `tests/test_timbre_closure.py`
- [ ] `tests/test_models_codec_closure.py`

**Sin cambios deliberados:** `timbre/reports.py`, `timbre/delivery.py`, `timbre/codec.py`,
`timbre/guard.py`, `timbre/quota.py`, `tests/replay/golden/*`.

### 4.3 Pruebas por entrada pública

`read_foto`, en `tests/test_lector_closure.py::TestClosureReading`:

- [ ] `test_reads_closure_signal_from_real_orchestrator_fixture`
- [ ] `test_reopen_marker_after_closure_returns_reopened`
- [ ] `test_second_closure_after_reopen_returns_newest_closed_id`
- [ ] `test_markers_in_code_fences_quotes_or_user_messages_are_ignored`
- [ ] `test_worker_messages_never_produce_closure_signal`
- [ ] `test_streaming_or_open_turn_closure_waits_for_completion`
- [ ] `test_short_first_line_closure_in_long_message_needs_no_uncapped_reread`
- [ ] `test_truncated_closure_line_rereads_uncapped_and_fails_open_on_error`
- [ ] `test_undated_or_unidentified_declaration_fails_open`
- [ ] `test_invalid_entries_or_order_leaves_closure_none`
- [ ] `test_no_durable_transcript_leaves_closure_none`
- [ ] `test_closure_is_read_from_the_widest_window`

`detect`, en `tests/test_detector_closure.py::TestProjectClosure`:

- [ ] `test_declared_closure_suppresses_f5_and_emits_f11_with_summary`
- [ ] `test_empty_summary_uses_spanish_fallback_and_long_summary_trims_cleanly`
- [ ] `test_without_closure_signal_f5_still_fires_as_today`
- [ ] `test_new_worker_pr_activity_or_reopen_marker_reopens_the_project`
- [ ] `test_a_worker_report_during_or_after_closing_turn_keeps_project_open_and_fires_f8`
- [ ] `test_unreadable_reports_or_prs_keep_the_project_open`
- [ ] `test_unowned_pr_in_shared_repo_does_not_block_closure`
- [ ] `test_local_project_without_repo_can_close`
- [ ] `test_killing_a_worker_after_closure_does_not_reopen_the_project`
- [ ] `test_waiting_input_worker_keeps_project_open`
- [ ] `test_future_dated_closure_waits_for_clock`
- [ ] `test_pre_closure_f1_f7_remembered_cut_and_f10_are_suppressed_while_closed`

`run_tick` y `cli.main`, en `tests/test_timbre_closure.py::TestTheClosedProjectOf20261206`:

- [ ] `test_a_declared_closure_stops_f5_and_sends_one_sticky_telegram` (caso `proj-caso`:
      con trabajador `proj-caso-20` vivo e `idle`, 0 PRs abiertos y cierre a las 10:02Z;
      en ticks de 10:03Z, 12:04Z, 14:04Z y 16:05Z sale exactamente 1 Telegram
      `F11_project_closed` con el resumen y 0 envíos `F5_stalled_2h`).
- [ ] `test_without_closure_signal_f5_still_fires_as_today` (misma fixture sin cierre:
      suena `F5_stalled_2h` a las 12:04Z a David y al coordinador).
- [ ] `test_new_work_reopens_and_a_second_closure_sends_a_second_telegram` (reapertura por
      trabajador nuevo y segundo cierre con nuevo `entry_id` envía un segundo Telegram con
      llave distinta).
- [ ] `test_closure_mark_is_sticky_and_survives_seven_day_prune` (salto de +10 días: 0
      Telegrams repetidos).
- [ ] `test_failed_closure_telegram_is_queued_retried_and_marked_sticky` (fallo de Telegram
      en tick 1, recuperación en tick 2 en fase `EARLY`, marca `sticky=True` en disco y
      supervivencia tras salto de +10 días).
- [ ] `test_unreadable_reports_keep_the_project_open_and_do_not_send_f11`
- [ ] `test_gh_failure_keeps_project_open_and_holds_closure`
- [ ] `test_rules_sync_turn_on_closed_coordinator_does_not_reopen_or_resend`
- [ ] `test_closing_turn_closes_prior_quota_wait_and_sends_closure_telegram`
- [ ] `test_closure_in_silenced_project_waits_until_unsilenced`
- [ ] `test_dry_run_announces_closure_telegram_and_writes_nothing`
- [ ] `test_detect_state_dir_reproduces_closure_dry_run_tick`
- [ ] `test_the_tick_reads_ao_the_same_number_of_times_as_before`

`run_tick` (aislamiento), en `tests/test_tick_isolation.py`:

- [ ] `test_a_failed_orchestrator_transcript_read_skips_the_project`
- [ ] `test_closure_waits_cleanly_when_daemon_is_offline`
- [ ] `test_closure_outside_only_project_is_untouched`

Códec, `Ledger` y redactor, en `tests/test_models_codec_closure.py` y
`tests/test_fixtures_neutral.py`:

- [ ] `test_a_saved_foto_without_closure_loads_as_none`
- [ ] `test_an_invalid_closure_kind_is_refused_by_name`
- [ ] `test_state_with_sticky_f11_mark_round_trips_cleanly`
- [ ] `test_the_redactor_knows_the_f11_key_and_closure`

Reglas, en `tests/test_rules.py`:

- [ ] `test_sync_updates_closure_rules_preserving_manual_prefix_verbatim`

## 5. Compuertas del PR de código, despliegue y dogfooding

### 5.1 Compuertas antes de integrar el PR de código

1. **Suite completa en verde.** `python3 -m unittest discover -s tests -q` con 0 fallas y
   CI del repositorio en verde. Salida pegada en el PR.
2. **Rojo antes, verde después.** Los cuatro archivos de pruebas nuevos fallan sobre `main`
   (`e6b79a7`) y pasan sobre la rama `timbre/cierre-encargo`. Ambas salidas reales pegadas
   en el PR.
3. **Red de reproducción intacta.**
   `python3 tools/replay_diff.py --base e6b79a7 --seeds 500 --state-bytes` termina con
   `500 semillas, 0 con diferencias no declaradas`, sin modificar `tests/replay/golden/`.
4. **Líneas de código y límites.** Salida de `python3 tools/medir_codigo.py timbre/*.py`
   antes y después; ningún archivo pasa de 1000 líneas ni ninguna función de `detector.py`
   pasa de 80.
5. **Coste sin lecturas extra.** `test_the_tick_reads_ao_the_same_number_of_times_as_before`
   en verde.
6. **Revisión y merge.** Revisión por Opus (`ao review trigger <worker_id> --agent claude-code --model opus --effort high`),
   tope de 3 rondas más 1 relevo fuerte si queda P0/P1 real. Merge con
   `gh pr merge <n> --merge --match-head-commit --delete-branch` solo con `approved` sobre
   el `headRefOid` exacto (o cierre de ronda 3 sin P0/P1 reales).

### 5.2 Despliegue (sin esperas por tiempo, orden estricto)

Según `AGENTS.md` §Where the tick runs, una máquina tras otra tras comprobar la anterior:

1. **MacBook Pro** (carpeta de producción local):
   - `git -C <produccion> fetch origin && git -C <produccion> checkout main && git -C <produccion> pull --ff-only`
   - Comprobar el siguiente tick: `commit=<sha nuevo>` y `status=ok`.
2. **Mac Mini** (`ssh mini`, carpeta de producción):
   - Mismo fetch/checkout/pull `--ff-only` y comprobación del siguiente tick (`commit=<sha nuevo>`, `status=ok`).
3. **Gon-PC** (`ssh pc`, carpeta de producción):
   - Mismo fetch/checkout/pull `--ff-only` y comprobación del siguiente tick (`commit=<sha nuevo>`, `status=ok`).

Si una máquina falla la comprobación, se revierte esa máquina a `e6b79a7` y se detiene con
`ao report --stuck`. Al completar las tres máquinas, desde la carpeta de producción se
corre `timbre rules sync <proyecto>` en todos los proyectos registrados y se verifica
`in_sync: true` con `timbre rules check <proyecto> --json`, confirmando que `proj-caso`
conserva su regla manual previa al bloque `TIMBRE-RULES:BEGIN`.

### 5.3 Verificación de dogfooding de punta a punta

Al terminar el despliegue en las tres máquinas, el coordinador de `goncloud-timbre` aplica
su propia regla nueva:

1. Mata sus trabajadores y revisores con `ao session kill <id>`.
2. Corre `ao session cleanup -p goncloud-timbre -y`.
3. Declara el cierre en la primera línea de su mensaje final con
   `CIERRE_ENCARGO: <resumen del despliegue y verificaciones>`.
4. En el tick siguiente, comprueba en `<state_dir>/events.jsonl` la línea real
   `{"event": "notified_david", "kind": "F11_project_closed", "project_id": "goncloud-timbre", "fact_key": "f11:goncloud-timbre:..."}`
   y confirma que un segundo tick ya no emite ningún evento nuevo para ese cierre.

## 6. Riesgos y seguimiento (P2)

Ninguno bloquea la primera versión. Si el revisor pide seguimiento, pasan a un issue antes
del merge del PR de código:

| # | Riesgo (P2) | Medida o condición | Mitigación |
| --- | --- | --- | --- |
| 1 | El coordinador se mata a sí mismo antes del siguiente tick (antes de 60 s). | `_transcripts` omite sesiones con `is_terminated=True`. | `rules/orchestrator.md` indica explícitamente no cerrar la sesión del coordinador al declarar el cierre. Si ya mató a sus trabajadores, tampoco suena F4 ni F5. |
| 2 | El coordinador desobedece la regla y entierra `CIERRE_ENCARGO:` en medio de un mensaje >400 caracteres (entre el carácter 145 y el -145). | `--cap 400` con `head_tail` omite el medio del texto. | Falla abierto (el proyecto queda abierto, nunca silenciado en falso). La regla pide primera línea. |
| 3 | Un proyecto cerrado recibe ~20 o más turnos posteriores de `rules sync` o charla manual y `CIERRE_ENCARGO:` sale de la ventana de 60 entradas. | `TURN_TRANSCRIPT_ENTRIES = 60`. | Si el coordinador mató a sus trabajadores al cerrar, `_has_pending_work` ya es `False` y F5 sigue callado. |
| 4 | Un coordinador en modo Terminal UI no tiene transcript durable. | 0 de 15 coordinadores medidos hoy usan Terminal UI (15/15 usan `chat`). | `_read_transcript` devuelve `None` y falla abierto de forma segura. |
| 5 | La red de reproducción no genera mensajes con `CIERRE_ENCARGO:`. | Por construcción de `tests/replay/harness.py`. | Cubierto por las pruebas nuevas en `read_foto`, `detect` y `run_tick` más la prueba de alambre en `tests/test_replay_golden.py`. |
| 6 | Una fila malformada en `reports` es descartada por `_parse_report_row`. | Comportamiento existente de `timbre/reports.py`. | Sin cambios en `reports.py`; anotado igual que en el plan de F10. |

## Apéndice A. Evidencia y cómo repetirla

Todos los comandos corren en solo lectura y no escriben en `ao.db` ni en `state_dir`.

**A.1 Verificación de `ao.db` en `mode=ro` (esquema y conteo de reportes por `sessions.kind`).**

```python
import json, sqlite3, subprocess
from pathlib import Path
from urllib.parse import quote
from timbre.lector import resolve_ao_binary

ao = resolve_ao_binary()
status = json.loads(
    subprocess.run([ao, "status", "--json"], capture_output=True, text=True, timeout=15).stdout
)
uri = "file:" + quote((Path(status["dataDir"]) / "ao.db").as_posix(), safe="/:") + "?mode=ro"
conn = sqlite3.connect(uri, uri=True, timeout=3.0)
try:
    print(list(conn.execute("SELECT kind, COUNT(*) FROM sessions GROUP BY kind")))
    print(list(conn.execute(
        "SELECT COALESCE(s.kind, '?'), r.state, r.delivery_state, COUNT(*) "
        "FROM reports r LEFT JOIN sessions s ON s.id = r.session_id "
        "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"
    )))
    print(list(conn.execute("SELECT session_mode, COUNT(*) FROM sessions WHERE kind='orchestrator' GROUP BY 1")))
finally:
    conn.close()
```

Resultado medido el 2026-12-06 con AO `0.15.9` (`commit b9504148a7f8`):
- `sessions.kind`: `orchestrator` 15, `worker` 100.
- `orchestrator` `session_mode`: `chat` 15 de 15.
- `reports`: 175 filas de `worker`, 0 de `orchestrator`.

**A.2 Verificación de rechazo en el binario `ao` (`service/report.(*Service).Create`).**

```bash
nm -n "/Applications/Agent Orchestrator.app/Contents/Resources/daemon/ao" \
  | grep 'service/report.(\*Service).Create$'
# objdump -d en ese rango muestra comparación literal contra "worker" (6 bytes)
# y construcción del error REPORT_WORKER_REQUIRED:
# "Reports can only be created by worker sessions"
```

**A.3 Verificación del prefijo manual y de `events.jsonl`.**

- `ao project get <proj-caso> --json`: `config.orchestratorRules` trae 1759 caracteres
  antes de `<!-- TIMBRE-RULES:BEGIN -->` y contiene `<!-- TIMBRE-RULES:END -->`.
- `<state_dir>/events.jsonl`: 6 eventos `F5_stalled_2h` en `proj-caso` (12:03:39Z,
  14:04:25Z, 16:05:15Z del 2026-12-06), 6 en `proj-b` (2026-12-01) y 6 en `proj-c`
  (2026-12-06).

## Apéndice B. Alternativas descartadas

| Alternativa | Por qué se descartó |
| --- | --- |
| `ao report --done` del coordinador | Rechazado por AO 0.15.9 con `REPORT_WORKER_REQUIRED` («Reports can only be created by worker sessions»). 0 reportes de coordinadores en `ao.db`. |
| Subcomando `timbre close <pid> --note ...` | `timbre` no está en `PATH`, `/usr/bin/python3` en macOS es 3.9.6, las rutas de producción cambian entre máquinas, puede chocar con sandboxes y `timbre.tick.lock`, y sacaría la verdad fuera de `Foto`. |
| `ao artifact add cierre.md` + lectura de `session_artifacts` | Obliga a crear y registrar archivos ficticios que ensucian la pestaña de Artifacts, y exige tocar una nueva tabla de `ao.db` y leer archivos externos, rompiendo el invariante CLI-only de `AGENTS.md`. |
| `ao session rename` con prefijo `[CERRADO]` | Sobreescribe el nombre de la sesión en la interfaz, no trae fecha del cierre ni espacio para el resumen y `SessionSnapshot` no lee `displayName`. |
| Autocierre con `ao session kill` del coordinador sin señal | No entrega resumen a David y, si quedó un trabajador vivo, dispara `F4_orch_terminated` (verificado a las 17:31:19Z en `proj-caso`). |
| Inferir cierre cuando los trabajadores sin PR llevan tiempo ociosos | Prohibido por el encargo: un trabajador ocioso sin PR puede estar atorado de verdad, que es el motivo por el que existe F5. |
| Usar cualquier mensaje `role=user, origin=human` como reapertura | Medido en AO 0.15.9: `ao send --steer` de Timbre y de `rules sync` llega con `origin: "human"`. Además, una pregunta breve de David en chat no debe reabrir el proyecto. |
| Marcar `F11_project_closed` sin `sticky=True` | `Marks.prune` borra marcas no sticky a los 7 días, lo que repetiría el Telegram de cierre cada semana mientras la sesión siga viva y quieta. |
| Cambiar `TURN_TRANSCRIPT_CAP` de 400 a 1000 | Rompería los dobles y fixtures existentes que verifican `--cap 400` y aumentaría el payload de cada tick en todos los trabajadores. |

## Apéndice C. Lecturas y principios aplicados

**Lecturas obligatorias antes de editar en el PR de código.** `AGENTS.md` entero,
`rules/orchestrator.md`, `timbre/models.py`, `timbre/transcripts.py`, `timbre/lector.py`,
`timbre/detector.py`, `timbre/decide.py`, `timbre/ledger.py`, `timbre/texts.py`,
`tools/redact_state.py` y `tests/test_timbre_dead_turn.py`.

**Principios que cambiaron una decisión concreta en este plan:**

- **Prove It Works.** Verificar el contrato real en `ao.db` y en el binario `ao` 0.15.9
  antes de diseñar reveló `REPORT_WORKER_REQUIRED`, el recorte `head_tail` de 145
  caracteres, el `origin: "human"` de `ao send --steer` y el salto de `lastActivityAt` al
  hacer `ao session kill`. Cambió la señal de `ao report --done` a `CIERRE_ENCARGO:` en
  primera línea y evitó invalidar el cierre por trabajadores ya terminados.
- **Architect y Foundational Thinking.** Comparar la señal en transcript frente a un CLI
  local (`timbre close`) mantuvo `Foto` como única fuente de verdad observada y `detect()`
  como función pura, con `ClosureSignal` tipado y cero cambios en `codec.py`, `reports.py`
  o `delivery.py`.
- **Model the Domain y Type System Discipline.** `ClosureSignal` con
  `ClosureKind = Literal["closed", "reopened"]` y `KindSpec.sticky` como columna de
  `KINDS` reemplazan banderas sueltas y cumplen `TestOneSourcePerKind`.
- **Boundary Discipline.** Todo el parseo de bloques de código, truncamiento, `streaming`,
  fechas e ids ocurre en `timbre/transcripts.py`; `detector.py` solo recibe un
  `ClosureSignal | None` tipado.
- **Make Operations Idempotent.** La llave `f11:<pid>:<orch>:<entry_id>` más `sticky=True`
  y el soporte de `QueuedAlert.from_dict` garantizan convergencia sin duplicados ante
  fallos de Telegram, reinicios y la poda de 7 días.
- **Laziness Protocol.** Cero lecturas nuevas a AO en ticks normales, cero cambios en
  `reports.py`, `delivery.py` y `codec.py`, cero aumento de versión en `Foto` y `state.json`.
- **Encode Lessons in Structure.** Prueba de alambre `TestTheReplayWorldNeverDeclaresClosure`
  en `tests/test_replay_golden.py`, fila nueva en `AGENTS.md` verificada por
  `test_agents_md_cites_only_existing_symbols`, y `f11:` registrado en `KEY_PREFIXES` y
  `tools/redact_state.py`.
