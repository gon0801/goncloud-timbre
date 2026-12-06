# Plan: revisión estructural de Timbre sin cambiar comportamiento externo

Autor: implementador Fase 0, 2026-12-06.
Base: `origin/main` en `8f78b56f048904ff0067ff6dc4c4883d16af113e`.
Entregable de este PR: únicamente `docs/plans/2026-12-06-revision-estructural/plan.md` (sin código ni pruebas).

## Cómo leer este plan

La sección 0 fija la línea base medida en `8f78b56f` (conteos exactos de líneas y superficie actual de los archivos implicados). La sección 1 fija el alcance, las invariantes no negociables y el orden de los 7 PRs pequeños, garantizando que ningún archivo de código o prueba supere 1000 líneas en ningún PR intermedio ni final. La sección 2 detalla el diseño, los tipos, las firmas y las pruebas «falla antes / pasa después» de cada uno de los 7 bloques obligatorios. La sección 3 contiene la matriz de fallos completa por frontera respondiendo los 5 puntos obligatorios. La sección 4 fija las compuertas de verificación, neutralidad, auditoría acumulada y despliegue. La sección 5 anota límites P2 y decisiones fuera de alcance.

---

## 0. Punto de partida medido en `origin/main` (`8f78b56f`)

Medición con `tools/medir_codigo.py` sobre `8f78b56f048904ff0067ff6dc4c4883d16af113e`:

```text
timbre/*.py: total 11627 | código 9106 | docs+comentarios 973 | en blanco 1548
tools/*.py + 3 tests críticos: total 4409 | código 3504 | docs+comentarios 350 | en blanco 555
```

Conteo físico exacto de líneas por archivo inspeccionado (tope enforced por `TestNoCodeFileExceeds1000Lines` y `TestFileSizes`: **1000 líneas**):

| Archivo | Líneas en `8f78b56f` | Margen al tope (1000) | Bloques que lo tocan |
| --- | ---: | ---: | --- |
| `tests/test_models_codec.py` | 1000 | 0 | Bloque 7 (PR1) |
| `tests/test_architecture.py` | 994 | 6 | Bloque 7 (PR1), luego lints en PR2–PR7 |
| `tests/test_tools.py` | 986 | 14 | Bloque 7 (PR1) |
| `tools/replay_diff.py` | 931 | 69 | Bloque 7 (PR1) |
| `timbre/decide.py` | 872 | 128 | Bloque 4 (PR4), Bloque 2 (PR7) |
| `timbre/detector.py` | 850 | 150 | Bloque 4 (PR4) |
| `timbre/cli.py` | 813 | 187 | Bloque 6 (PR2), Bloque 1 (PR6) |
| `timbre/lector.py` | 795 | 205 | Bloque 3 (PR5) |
| `timbre/quota.py` | 782 | 218 | Bloque 5 (PR3) |
| `timbre/delivery.py` | 764 | 236 | Bloque 2 (PR7) |
| `timbre/models.py` | 615 | 385 | Bloque 4 (PR4) |
| `timbre/transcripts.py` | 588 | 412 | Bloque 3 (PR5) |
| `timbre/texts.py` | 502 | 498 | Sin cambios funcionales (solo consulta) |
| `timbre/ledger.py` | 501 | 499 | Bloque 6 (PR2, si aplica), solo lectura/uso |
| `timbre/tick.py` | 444 | 556 | Bloque 6 (PR2), Bloque 1 (PR6), Bloque 2 (PR7) |
| `timbre/baseline.py` | 371 | 629 | Bloque 4 (PR4) |
| `timbre/store.py` | 350 | 650 | Sin cambios de formato; contrato de escritura atómica |
| `timbre/outlets.py` | 245 | 755 | Bloque 2 (PR7) |
| `timbre/codec.py` | 158 | 842 | Sin cambios (contrato congelado) |
| `timbre/keys.py` | 152 | 848 | Sin cambios (claves y CIDs congelados) |

### Hallazgos estructurales concretos medidos en `8f78b56f`

1. **Cuatro archivos pegados al tope de 1000 líneas.** `tests/test_models_codec.py` (1000), `tests/test_architecture.py` (994), `tests/test_tools.py` (986) y `tools/replay_diff.py` (931) bloquean añadir lints arquitectónicos o pruebas de caracterización sin partirse primero.
2. **Escritura no fail-safe en `silence rm`.** `timbre/cli.py::_silence_rm` (líneas 459–461) persiste primero `store.save(silence_path)` y después `ledger.save(state_path)`, además de emitir `remigrated_v1` en `events.jsonl` (línea 446) antes de que `ledger.save` termine. Un fallo entre ambas escrituras deja el proyecto sin silencio con la racha vieja (`unanswered_streak >= 2`) intacta.
3. **Recorrido del tick duplicado.** `timbre/cli.py::_emit_plan` (líneas 233–286) replica paso por paso `timbre/tick.py::run_tick` (líneas 404–441), creando riesgo de deriva entre `timbre tick --dry-run` y `timbre detect --state-dir`.
4. **Decisiones previas al efecto y `outlet.rehearses` dispersos en `delivery.py`.** `timbre/delivery.py` contiene exactamente **8 lecturas de `outlet.rehearses`** (líneas 133, 274, 312, 429, 469, 517, 567 y 719), decide en ejecución la ausencia de coordinador, la deferencia por actividad no `idle`, el `cid` y el texto del aviso, y la elegibilidad por racha (`escalates`). Además `Plan.notices` mezcla `PlannedNotice | DavidAlert` (forzando `isinstance(item, DavidAlert)` en líneas 416, 427 y 635) y `Notice.target` está anotado como `Any` (`timbre/decide.py:269`).
5. **Cuatro recorridos crudos del mismo transcript y copia de 10 campos.** En `timbre/transcripts.py`, `_parse_progress` (líneas 71–139), `_parse_closure` (217–259), `_turn_reply` (262–291) y `_window_covers_turn` (437–470) re-validan y recorren los diccionarios crudos de `payload["transcript"]["entries"]`; `_parse_progress` y `_window_covers_turn` re-implementan el parseo de `createdAt` en vez de reutilizar `_entry_at`; `_read_transcript` duplica la relectura `--cap 0` (líneas 532–550 y 568–581) y devuelve un `TranscriptRead` de 10 campos que `timbre/lector.py::_transcripts` (líneas 613–625) vuelve a copiar uno a uno con `replace(session, ...)`.
6. **Política duplicada de PRs ilegibles y tres escaneos de `pending_reports`.** La regla de cuándo un proyecto tiene PRs ilegibles (`GapScope.PRS` o `failed_gh_repos`) vive duplicada en `timbre/decide.py::View.of` (líneas 96–103) y `timbre/detector.py::_prs_unreadable` (líneas 668–680). En `timbre/detector.py`, `_f8` (425–428), `_f10` (519–522) y `_project_closure` (724–730) escanean `foto.pending_reports` tres veces por proyecto y tick.
7. **Mutabilidad defensiva y función híbrida en la máquina de cuota.** `QuotaWait` (`timbre/quota.py:190`) es mutable con `seen_turn_ids: list[str]`, obligando a copiar con `_copy_wait` en `step`, `after_probes` y `ack_notice`. `_advance_wait` (líneas 564–662, 99 líneas) mezcla la entrada de una espera nueva (`wait is None`) con la actualización de una espera viva.

---

## 1. Meta, invariantes y secuencia de PRs

### Meta

Corregir las 7 debilidades estructurales medidas sin alterar el comportamiento observable de Timbre (envíos `ao send`, `--recover-only`, Telegrams a David, silencios, claves, `client_message_id`, textos, orden de eventos y bytes de `state.json`), excepto la corrección deliberada del orden fail-safe de escritura ante fallo inyectado en `silence rm` (Bloque 6).

### Invariantes no negociables en cada PR

1. **Equivalencia verificada por red de reproducción:** en cada PR (PR1 a PR7), `tools/replay_diff.py --base 8f78b56f048904ff0067ff6dc4c4883d16af113e --seeds 500 --state-bytes` debe cerrar con **0 diferencias** y sin añadir ninguna `expected_diff`.
2. **Suite completa y goldens intactos:** `python -m unittest discover -s tests -q` en verde, `tests/test_replay_golden.py` en verde sin tocar `tests/replay/golden/`, `tests/test_structure.py` (`TestAgentsMdCitations` y `TestFileSizes`) en verde.
3. **Tope de 1000 líneas en todo PR intermedio y final:** ningún archivo bajo `timbre/*.py`, `tools/*.py`, `tests/*.py` o `tests/*/*.py` puede exceder 1000 líneas en ningún commit integrable.
4. **Cero cambio de formato persistido ni de claves:** `state.json` v2 (y cold start de v1), `silence.json`, `repo_cache.json`, `events.jsonl`, `Foto`/`Hecho` JSON, todas las claves de `timbre/keys.py` y todos los CIDs se conservan byte a byte.
5. **Superficie pública preservada:** se conservan las firmas públicas de `run_tick`, `main`, `read_foto`, `detect`, `execute`, `timbre.__all__` y `tools/replay_diff.py`.
6. **Cero debilitamiento de pruebas:** ninguna aserción existente se relaja ni se borra; al mover pruebas o actualizar el tipo inmutable de `seen_turn_ids` (`list` a `tuple`), se preservan los valores exactos comprobados.

### Secuencia ordenada de 7 PRs

El orden está elegido por dependencias técnicas y presupuesto de líneas:

| Orden | PR / Rama sugerida | Bloque | Por qué va en este lugar | Impacto máximo en líneas por archivo |
| --- | --- | --- | --- | --- |
| PR1 | `timbre/rev-01-descomposicion` | Bloque 7 | Abre margen inmediato en los 4 archivos pegados al tope (1000, 994, 986, 931 líneas) antes de añadir lints y pruebas en PR2–PR7. Cero cambios en `timbre/`. | Todos los archivos partidos quedan ≤ 680 líneas. |
| PR2 | `timbre/rev-02-silence-rm-seguro` | Bloque 6 | Corrige un riesgo real de consistencia ante crash entre `silence.json` y `state.json` de forma aislada antes de tocar `cli.py` en PR6. | `cli.py` baja (~770 L); `tick.py` sube (~490 L). |
| PR3 | `timbre/rev-03-cuota-inmutable` | Bloque 5 | Deja `QuotaWait` inmutable y `quota.py` más claro antes de refactorizar `decide.py`/`delivery.py`. | `quota.py` baja (~745 L). |
| PR4 | `timbre/rev-04-legibilidad-indices` | Bloque 4 | Unifica `Foto.pr_unreadable_projects()` y elimina trabajo redundante en `decide.py`, `detector.py` y `baseline.py`, reduciendo `decide.py` antes del PR7. | `models.py` (~630 L), `decide.py` (~864 L), `detector.py` (~835 L). |
| PR5 | `timbre/rev-05-transcript-window` | Bloque 3 | Limpia la frontera AO de transcripts y elimina `TranscriptRead` y la copia de 10 campos en `lector.py`. Independiente de `decide`/`delivery`. | `transcripts.py` (~560 L), `lector.py` (~780 L). |
| PR6 | `timbre/rev-06-tick-unificado` | Bloque 1 | Unifica `cli._emit_plan` y `tick.run_tick` sobre `TickEnv.run(...)` antes del PR7, de modo que cualquier ajuste en `decide`/`execute` impacta un único recorrido por construcción. | `cli.py` (~725 L), `tick.py` (~495 L). |
| PR7 | `timbre/rev-07-plan-completo-outlets` | Bloque 2 | Completa `Plan` con acciones discriminadas, elimina las 8 lecturas de `outlet.rehearses` y `Notice.target: Any` sobre una base ya limpia, unificada y con margen en todos los archivos. | `decide.py` (~930 L, o ≤ 760 L si se extraen tipos puros a `timbre/plan.py`), `delivery.py` (~490 L), `outlets.py` (~430 L). |

> **Regla de guarda de tamaño para PR7:** si durante la implementación de PR7 `timbre/decide.py` supera 920 líneas, los tipos de datos puros del plan (`View`, `Held`, `Retention`, `Notice`, `DavidAlert`, las 5 acciones discriminadas y `Plan`) se ubican en `timbre/plan.py` y se re-exportan desde `timbre/decide.py` sin romper ningún import ni superar 1000 líneas.

---

## 2. Diseño detallado por bloque y pruebas «falla antes / pasa después»

### PR1 (Bloque 7): Descomposición antes del tope

**Objetivo.** Partir por dominios cohesionados los 4 archivos cercanos al límite de 1000 líneas sin debilitar ninguna aserción ni desplazar complejidad artificialmente.

**Particiones exactas:**

1. **`tests/test_models_codec.py` (1000 L) en 3 archivos:**
   - `tests/support/codec_cases.py` (~185 L): constantes `T0`–`T3`, constructores de datos de prueba (`project`, `turn`, `progress`, `report`, `session`, `review`, `pull_request`, `gap`, `foto`, `hecho`) y la clase base `ModelCase`.
   - `tests/test_models_codec.py` (~470 L): modelos hoja y reglas compartidas (`TestProjectInfo`, `TestTurnSnapshot`, `TestProgressSnapshot`, `TestPendingReport`, `TestReviewSnapshot`, `TestPrSnapshot`, `TestReadGap`, `TestSharedTimestampShape`, `TestMessagesNameFieldAndType`).
   - `tests/test_models_codec_aggregates.py` (~370 L): modelos compuestos de nivel superior (`TestSessionSnapshot`, `TestFoto`, `TestHecho`), alineado con la convención existente (`test_models_codec_closure.py`, `test_models_codec_dead_turn.py`, `test_models_codec_order.py`). Ningún archivo hermano importa de `test_models_codec.py` (verificado en `8f78b56f`).

2. **`tests/test_architecture.py` (994 L) en 2 archivos:**
   - `tests/test_architecture.py` (~480 L): invariantes de modelo, dominio y tamaño (`TestTheDetectorStaysOneFunctionPerRule`, `TestEveryKeyComesFromKeys`, `TestOneSourcePerKind`, `TestOneSourcePerNoticeFact`, `TestThresholdsHaveOneSource`, `TestNoCodeFileExceeds1000Lines`).
   - `tests/test_architecture_boundaries.py` (~515 L): invariantes de estado, ciclo del tick, outlets y eliminación de v1 (`TestOnlyTheLedgerTouchesPersistentMaps`, `TestOnlyProjectsIsReadInOnePlace`, `TestQuotaWaitChangesOnlyInQuota`, `TestRunTickFitsOnAScreen`, `TestDryRunIsDecidedInOnePlace`, `TestOnlyTheOutletSends`, `TestStateWritesHaveOneHome`, `TestNoV1CodePathsRemain`).
   - Actualizar en el mismo PR las citas de la tabla `## Rules and what enforces them` en `AGENTS.md` que apuntaban a clases movidas a `tests/test_architecture_boundaries.py`, para que `tests/test_structure.py::TestAgentsMdCitations` siga pasando.

3. **`tools/replay_diff.py` (931 L) en 2 archivos:**
   - `tools/replay_proofs.py` (~530 L): pruebas puras de equivalencia de trazas (`ESCALATION_MARK`, `REHEARSAL_NOTICE`, `b4_difference`, `text_only_change`, `restore_texts`, `dry_run_after_wake`, `f2b_silence`, `sticky_difference`, `declared_difference`, `_notice_cid`, patrones `_ENGLISH_SUMMARIES`/`_SPANISH_SUMMARIES`/`_F2B_KEY`/`_NOTICE`).
   - `tools/replay_diff.py` (~410 L): CLI, manejo de worktrees, ejecución paralela (`run_full`), comparación de `state.json` (`state_json_mismatch`, `normalize_state_json`, `head_dead_fields`), lectura/escritura de goldens y re-exportación de los símbolos públicos de `replay_proofs` para mantener compatibilidad total con `tests/test_replay_golden.py` y `tests/test_tools.py`.
   - **Carga segura bajo `python3 -I` e `importlib.util.spec_from_file_location`:** tanto `tests/test_replay_golden.py:45` como `tests/test_tools.py:25` cargan `tools/replay_diff.py` directamente por ruta sin `tools/` en `sys.path`. `tools/replay_diff.py` cargará `tools/replay_proofs.py` por ruta hermana (`Path(__file__).resolve().with_name("replay_proofs.py")`) con caché en `sys.modules` para que funcione de forma idéntica bajo `python3 tools/replay_diff.py`, `python3 -I tools/replay_diff.py` y `spec_from_file_location`.

4. **`tests/test_tools.py` (986 L) en 2 archivos:**
   - `tests/test_tools.py` (~330 L): herramientas operativas y guardas de `state.json` (`TestDupSends`, `TestRedactState`, `TestReplayDiffGuards`).
   - `tests/test_replay_proofs.py` (~670 L): pruebas de diferencias declaradas y regresiones de la red (`TestOnlyAProvenB4IsDeclared`, `TestOnlyProvenTextsAreDeclared`, `TestOnlyAProvenF2bAfterASilenceIsDeclared`, `TestOnlyAProvenStickyIsDeclared`, `TestReplayDiffSeesRegressions`, `TestOnlyAProvenDryRunAfterWakeIsDeclared`).
   - Actualizar en el mismo PR las citas en `AGENTS.md` línea 138 hacia `tests/test_replay_proofs.py`.

**Prueba «falla antes / pasa después» (PR1):**
- Conteo de pruebas descubiertas por `unittest` antes y después: idéntico o estrictamente mayor (0 pruebas perdidas).
- Nueva prueba en `tests/test_tools.py` verificando que `tools/replay_diff.py` puede importarse con `python3 -I` y con `importlib.util.spec_from_file_location` sin `tools/` en `sys.path` y expone `declared_difference` y `main`, más aserción de que `tests/test_models_codec.py`, `tests/test_architecture.py`, `tests/test_tools.py` y `tools/replay_diff.py` tienen cada uno ≤ 700 líneas (falla en `8f78b56f`, pasa en PR1).

---

### PR2 (Bloque 6): Cierre seguro de `silence rm`

**Objetivo.** Encapsular `silence rm` en una operación con orden estrictamente fail-safe para que un fallo entre escrituras nunca reactive alertas con una racha obsoleta ni registre un evento fantasma en `events.jsonl`.

**Diseño.**
- Crear en `timbre/tick.py` la operación encapsulada `unsilence_project(state_dir: Path, project_id: str, *, machine: str | None = None, now: Callable[[], datetime] | None = None) -> UnsilenceResult` (dataclass congelado con `status: Literal["removed", "not_found", "busy"]`).
- Secuencia exacta bajo `OsLock(state_dir / "timbre.tick.lock")`:
  1. Si el lock no se adquiere: devolver `UnsilenceResult("busy")` sin tocar archivos.
  2. Cargar `store = SilenceStore.load(silence_path)`. Si está corrupto, propagar `StateCorruptionError` (ningún archivo cambia).
  3. Ejecutar `removed = store.remove(project_id)`. Si `not removed`: devolver `UnsilenceResult("not_found")` sin abrir `state.json` ni escribir nada.
  4. Si `state_path.is_file()`:
     - Cargar `ledger = Ledger.load(state_path)` (si está corrupto, propagar `StateCorruptionError` antes de escribir `silence.json`).
     - Ejecutar `ledger.attention.reset(project_id)` (reinicia `unanswered_streak` a `0` y borra el `WakeCheck` pendiente).
     - Comprobar `remigrated_alert(ledger, resolved_machine)`. Si corresponde y no está entregado ni en cola, encolar `QueuedAlert(..., kind="remigrated_v1", project_id=None)` en `ledger.alerts`.
     - **Primera escritura atómica:** `ledger.save(state_path)`.
     - **Solo tras éxito de `ledger.save`:** si se encoló `remigrated_v1`, emitir el evento vía `Telemetry` hacia `state_dir / "events.jsonl"` con los mismos campos exactos que hoy (`ts`, `event`, `machine`, `fingerprint`, `fact_key`, `notified=False`, `queued=True`, `deduped=False`).
  5. **Segunda escritura atómica:** `store.save(silence_path)`.
  6. Devolver `UnsilenceResult("removed")`.
- `timbre/cli.py::_silence_rm` pasa a delegar la transacción completa en `unsilence_project(...)` y solo formatea stdout/JSON y código de salida (sin cambios en el contrato CLI ni en los archivos escritos).

**Por qué el orden `ledger.save` -> `silence.save` es estrictamente fail-safe:**
- Si falla `ledger.save`: `silence.json` no se toca (el proyecto sigue silenciado), `state.json` sigue intacto y `events.jsonl` no registra ningún `remigrated_v1` fantasma. Reintentar `silence rm` converge al estado deseado.
- Si `ledger.save` triunfa y falla `silence.save` (o el proceso muere entre ambas escrituras): `state.json` ya tiene la racha en `0` (y el aviso `remigrated_v1` en cola si era v1), mientras `silence.json` conserva el silencio. El siguiente `run_tick` mantiene el proyecto silenciado (`suppressed_silenced`) en lugar de reactivar alertas con racha obsoleta. Al reintentar `silence rm`, `attention.reset` es idempotente (`0 -> 0`), `remigrated_v1` ya está en cola (no se duplica), `silence.save` limpia el silencio y el siguiente tick opera limpio con racha `0`.

**Pruebas «falla antes / pasa después» (PR2, en `tests/test_timbre_dispatch_silence.py` y `tests/test_ledger_migration.py`):**
1. **Fallo inyectado en la segunda escritura atómica durante `main(["silence", "rm", "proj-a", "--state-dir", ...])` seguido de `run_tick(...)`:**
   - Estado inicial: `proj-a` silenciado tras escalada (`unanswered_streak["proj-a"] == 2`) con un trabajador ocioso listo para emitir `F1_worker_idle`.
   - Se inyecta un `OSError("disk full")` únicamente en la segunda llamada a `atomic_write_json` (o al escribir `silence.json` tras escribir `state.json`).
   - En `8f78b56f` **falla**: la primera escritura era `silence.json` (se quita el silencio) y falla `state.json` (la racha queda en 2), por lo que el `run_tick` siguiente reactiva alertas y vuelve a escalar con la racha obsoleta.
   - En PR2 **pasa**: la primera escritura es `state.json` (racha en 0), falla `silence.json` (el proyecto sigue silenciado), el `run_tick` siguiente retiene `F1_worker_idle` bajo `suppressed_silenced` sin enviar ni escalar, y un reintento sano de `main(["silence", "rm", ...])` + `run_tick(...)` entrega el aviso normal con racha limpia.
2. **Fallo inyectado en `Ledger.save` sobre un `state.json` v1 durante `main(["silence", "rm", ...])`:**
   - Verifica que `silence.json` conserva el silencio y que `events.jsonl` no contiene ningún registro `remigrated_v1` fantasma (falla en `8f78b56f` porque `append_jsonl` se ejecutaba antes de `ledger.save`, pasa en PR2).

---

### PR3 (Bloque 5): Simplificar máquina de cuota

**Objetivo.** Hacer `QuotaWait` inmutable, eliminar copias defensivas manuales y separar con claridad entrada vs actualización de una espera de proveedor sin cambiar cadencias, prioridades, eventos ni formato persistido.

**Diseño en `timbre/quota.py`:**
1. **`QuotaWait` inmutable:**
   - `@dataclass(frozen=True, slots=True)`.
   - `seen_turn_ids: tuple[str, ...] = ()`.
   - En `__post_init__`, si algún llamador externo pasase una secuencia mutable, normalizar una vez con `object.__setattr__(self, "seen_turn_ids", tuple(self.seen_turn_ids))` solo si `not isinstance(self.seen_turn_ids, tuple)`, o mantener el invariante de tupla en construcción y `from_dict`. `from_dict` construye `tuple(...)`; `to_dict` sigue escribiendo `"seen_turn_ids": list(self.seen_turn_ids)` (JSON idéntico byte a byte).
2. **Copia superficial del mapa y `replace(...)`; eliminar `_copy_wait`:**
   - En `step`, `after_probes` y `ack_notice`: sustituir `{pid: _copy_wait(wait) for pid, wait in book.waits.items()}` por `waits = dict(book.waits)`.
   - Actualizar entradas con `waits[pid] = replace(wait, ...)`.
   - Eliminar `_copy_wait`.
3. **Separar `_advance_wait` en entrada y actualización:**
   - `_open_wait(pid, active, stop, stop_session, resume_source, now, default_provider) -> tuple[QuotaWait, tuple[Event, ...]]`: construye el `QuotaWait` inicial inmutable (con `seen_turn_ids=tuple(turn.id for _, _, turn in active)`, `resume_at`/`resume_source`/`next_check` según el tipo, `default_provider` solo si `BALANCE` sin proveedor nombrado) y devuelve el evento único `quota_wait_enter`.
   - `_update_wait(pid, wait, active, stop, stop_session, resume_source, now, default_provider) -> tuple[QuotaWait, tuple[Event, ...]]`: calcula `new_ids`, `kind_changed` (`supersedes(stop.kind, wait.kind)`), `adopted_hour`, produce el nuevo `QuotaWait` vía `replace(...)` y devuelve los eventos (`quota_wait_kind` si `kind_changed` y `quota_wait_update` si `new_ids or adopted_hour or kind_changed`).
   - `_quota_wait_event(name, pid, session_id, turn_id, wait) -> Event`: helper único para el diccionario de campos de `quota_wait_enter` y `quota_wait_update`.
   - `_resolve_wait` despacha directamente a `_open_wait` si `wait is None` y a `_update_wait` si `wait is not None`.
4. **Tests existentes de `QuotaWait`:** actualizar únicamente las 5 aserciones literales de `seen_turn_ids` de `["..."]` a `("...",)` en `tests/test_quota.py`, `tests/test_timbre_quota.py`, `tests/test_timbre_quota_replay.py` y `tests/test_timbre_reports.py`, sin debilitar ninguna comprobación.

**Pruebas «falla antes / pasa después» (PR3, en `tests/test_quota.py` y `tests/test_architecture_boundaries.py`):**
1. `test_quota_wait_is_frozen_and_seen_turn_ids_is_tuple` (vía `QuotaWait.from_dict` y `run_tick` cargando `Ledger.load`): intenta mutar `wait.kind = ...` esperando `dataclasses.FrozenInstanceError` y comprueba `isinstance(wait.seen_turn_ids, tuple)` (falla en `8f78b56f`, pasa en PR3).
2. `test_step_after_probes_and_ack_notice_keep_input_book_and_waits_immutable`: verifica que `book.waits[pid]` mantiene identidad o inmutabilidad y que `_copy_wait` ya no existe en `timbre/quota.py` (falla en `8f78b56f`, pasa en PR3).
3. Verificación por `run_tick` (en `tests/test_timbre_quota.py` y `tests/test_timbre_balance.py`) + `replay_diff.py --base 8f78b56f --seeds 500 --state-bytes` con **0 diferencias**.

---

### PR4 (Bloque 4): Una sola política de legibilidad e índices compartidos

**Objetivo.** Eliminar la duplicación de la política de PRs ilegibles entre `View.of` y `detector._prs_unreadable` (y proteger `Baseline`), y construir `reports_by_session` una sola vez por proyecto/tick para F8, F10 y F11.

**Diseño:**
1. **Consulta única en `Foto` (`timbre/models.py`):**
   - Añadir `Foto.pr_unreadable_projects(self) -> frozenset[str]` junto a `unread_projects()` y `unreadable_session_ids()`:
     ```python
     def pr_unreadable_projects(self) -> frozenset[str]:
         """Projects whose open PRs are unknown this tick (a `PRS` gap or failed `gh` repo)."""
         failed_repos = {repo.lower() for repo in self.failed_gh_repos}
         from_gaps = {
             pid for gap in self.gaps if gap.scope is GapScope.PRS for pid in gap.project_ids
         }
         if not failed_repos:
             return frozenset(from_gaps)
         from_gh = {
             project.id
             for project in self.projects
             if project.github_repo and project.github_repo.lower() in failed_repos
         }
         return frozenset(from_gaps | from_gh)
     ```
   - `timbre/decide.py::View.of`: reemplaza las líneas 96–103 por `pr_frozen = foto.pr_unreadable_projects()`.
   - `timbre/detector.py`: elimina `_prs_unreadable`; añade `pr_unreadable: frozenset[str]` en `_Tick` (calculado una vez al inicio de `detect()` con `foto.pr_unreadable_projects()`) y `_project_closure` (F11) comprueba `p.id in t.pr_unreadable`.
   - `timbre/baseline.py`:
     - `Baseline.advance(...)` hace `frozen_prs = pr_frozen | foto.pr_unreadable_projects()`, asegurando que ningún llamador directo de `Baseline.advance` descongele PRs ilegibles ni invente cierres/bordes de CI.
     - `Baseline.from_foto(foto)` excluye proyectos en `foto.pr_unreadable_projects()` al poblar `pr_ci` para `timbre detect --prev-foto`.
   - Nuevo lint AST en `tests/test_architecture_boundaries.py`: `failed_gh_repos` solo puede leerse en `timbre/models.py` (definición y `Foto.pr_unreadable_projects`) y construirse en `timbre/lector.py`.

2. **Índice compartido `reports_by_session` en `timbre/detector.py`:**
   - En `_projects(foto, projects)`: indexar `foto.pending_reports` en **una sola pasada** `reports_by_project: dict[str, dict[str, list[PendingReport]]]` y guardar en cada `_Project` el campo `reports_by_session: Mapping[str, tuple[PendingReport, ...]]` (envuelto en `MappingProxyType`).
   - `_f8`, `_f10` y `_project_closure` (F11) consultan `p.reports_by_session.get(session.id, ())` sin volver a iterar `t.foto.pending_reports`.
   - Para `_project_closure` se itera sobre `session in p.sessions` con `session.role == "worker"` y sus `p.reports_by_session.get(session.id, ())`, preservando equivalencia exacta con el filtro anterior `report.project_id == p.id and report.session_id in worker_ids`.

**Pruebas «falla antes / pasa después» (PR4):**
1. En `tests/test_architecture_boundaries.py`: lint AST `TestPrUnreadabilityHasOneSource` que falla si cualquier módulo fuera de `models.py`/`lector.py` lee `failed_gh_repos` o duplica `GapScope.PRS` para calcular PRs ilegibles (falla en `8f78b56f` marcando `timbre/decide.py` y `timbre/detector.py`, pasa en PR4).
2. En `tests/test_baseline.py`: prueba directa de `Baseline.advance(foto, ..., pr_frozen=frozenset())` con un `GapScope.PRS` y con `failed_gh_repos` en mayúsculas/minúsculas distintas, verificando que `pr_ci` se mantiene congelado por `Foto.pr_unreadable_projects()` (falla en `8f78b56f`, pasa en PR4).
3. En `tests/test_detector_closure.py` y `tests/test_detector_reports.py`: pruebas a través de `detect(foto)` confirmando que `F8`, `F10` y `F11` ven exactamente el mismo índice `reports_by_session` y que `GapScope.PRS` / `failed_gh_repos` mantienen abierto el proyecto en `F11` con la misma coincidencia insensible a mayúsculas que `View.of`.

---

### PR5 (Bloque 3): Tipar una sola ventana de transcript

**Objetivo.** Parsear la ventana de `ao session get` una sola vez en la frontera AO hacia un tipo `TranscriptWindow` con entradas tipadas, reutilizar `_entry_at`, centralizar la relectura uncapped (`--cap 0`) y hacer que `_read_transcript` devuelva `SessionSnapshot | AoError` eliminando `TranscriptRead` y la copia de 10 campos en `timbre/lector.py`.

**Diseño en `timbre/transcripts.py` y `timbre/lector.py`:**

1. **Tipos de frontera en `timbre/transcripts.py`:**
   ```python
   @dataclass(frozen=True, slots=True)
   class TranscriptEntry:
       id: str | None
       created_at: datetime | None
       sequence: int | None
       turn_id: str | None
       role: str | None
       kind: str | None
       origin: str | None
       activity_kind: str | None
       streaming: bool
       text: str | None
       summary: str | None

       @property
       def is_model_input(self) -> bool:
           return self.role == "user" or self.origin in ("human", "automation")

       @property
       def is_model_output(self) -> bool:
           return self.role == "assistant"

       @property
       def stable_id(self) -> str | None:
           for raw in (self.id, self.turn_id):
               if raw is not None and raw.strip():
                   cleaned = raw.strip()
                   return None if ":" in cleaned else cleaned
           return f"seq{self.sequence}" if self.sequence is not None else None


   @dataclass(frozen=True, slots=True)
   class TranscriptWindow:
       entries: tuple[TranscriptEntry, ...]
       entries_readable: bool
       oldest_first: bool
       has_more_before: bool | None
       has_turns: bool
   ```
2. **Parseo único en frontera `_parse_window(payload: Any) -> TranscriptWindow`:**
   - Valida `isinstance(payload, Mapping)` y `transcript = payload.get("transcript")` (`isinstance(transcript, Mapping)`).
   - Extrae `has_more_before = transcript.get("hasMoreBefore") if isinstance(transcript.get("hasMoreBefore"), bool) else None`.
   - Extrae `has_turns = "turns" in transcript and transcript.get("turns") is not None`.
   - Si `transcript.get("entries")` es una `list`: `entries_readable = True`, `oldest_first = transcript.get("order", "oldest_first") == "oldest_first"`, y construye `TranscriptEntry` para cada elemento `Mapping` reutilizando una única función de fecha (`_entry_at`) y `_entry_sequence`. Elementos que no sean `Mapping` se omiten exactamente como hoy; fechas inválidas o ausentes degradan a `created_at=None`; valores desconocidos de `role`, `kind`, `origin` o `sequence` degradan exactamente como hoy sin lanzar excepciones ni `CliContractError`.
   - Si `entries` falta o no es `list`: `entries=()`, `entries_readable=False`, `oldest_first=False`.
3. **Consumidores puros sobre `TranscriptWindow` (conservando nombres citados en `AGENTS.md`):**
   - `_parse_progress(window: TranscriptWindow) -> tuple[ProgressSnapshot | None, bool]`: usa `window.entries_readable`, `entry.is_model_input`, `entry.created_at`, `entry.sequence`, `entry.turn_id` y `_describe_entry(entry)` (cero llamadas duplicadas a `parse_utc_timestamp`).
   - `_parse_closure(window: TranscriptWindow, open_turn: TurnSnapshot | None) -> tuple[ClosureSignal | None, bool]`: comprueba `window.oldest_first`, recorre `window.entries` leyendo `entry.role`, `entry.kind`, `entry.streaming`, `entry.turn_id`, `entry.text`, `entry.created_at`, `entry.stable_id`.
   - `_turn_reply(window: TranscriptWindow, turn: TurnSnapshot | None) -> tuple[TurnReply, datetime | None]`: comprueba `turn is not None and window.oldest_first`, recorre `enumerate(window.entries)` usando `entry.turn_id`, `entry.created_at`, `entry.is_model_input`, `entry.is_model_output`.
   - `_window_covers_turn(window: TranscriptWindow, open_turn: TurnSnapshot | None) -> bool`: si `open_turn is None` o `window.has_more_before is False` devuelve `True` (preservando el caso `hasMoreBefore: False` aunque `entries` esté ausente); si `not window.entries_readable` devuelve `False`; calcula `min` de `entry.created_at` no nulos y compara `earliest <= open_turn.started_at`.
4. **Relectura uncapped centralizada (`--cap 0`):**
   - Extraer `_reread_uncapped(client: AoClient, session: SessionSnapshot, window_size: int, *, expect_turns: bool) -> tuple[TranscriptWindow, ParsedTurns | None] | None`: ejecuta `ao session get <session> --transcript {window_size} --cap 0 --json` con `item_scoped=True, want_object=True, counted=False`. Si falla (`AoError`) o si `expect_turns` y `_parse_turns` devuelve error de forma, devuelve `None` (degradación controlada: mantiene la ventana con cap o fail-open para `closure` igual que hoy).
   - Se invoca desde un único punto tanto cuando hay turnos y se truncó un error de cuota o un `CIERRE_ENCARGO:` como en el fallback sin turnos con `CIERRE_ENCARGO:` truncado.
5. **Eliminar `TranscriptRead` y la copia de 10 campos en `timbre/lector.py`:**
   - `_read_transcript(client: AoClient, session: SessionSnapshot) -> SessionSnapshot | AoError`:
     - Si AO indica "no durable transcript" / "terminal ui" (y el fallo no está en `_STOP_FAULTS`): devuelve `session` sin modificar.
     - Si hay `AoError`: devuelve ese `AoError`.
     - Si la lectura tuvo éxito: devuelve directamente `replace(session, ...)` con los campos enriquecidos (`last_turn`, `open_turn`, `progress`, `failed_turns`, `completed_turns`, `progress_readable`, `progress_covers_turn`, `last_turn_reply`, `last_turn_asked_at`, `closure`).
   - Eliminar la clase `TranscriptRead` (verificado por búsqueda en `8f78b56f`: ningún test ni `AGENTS.md` la referencia).
   - En `timbre/lector.py::_transcripts`: sustituir el bloque de 14 líneas `replace(session, ...)` por la recepción directa de `SessionSnapshot | AoError`.

**Pruebas «falla antes / pasa después» (PR5):**
1. En `tests/test_lector_turns.py`: prueba vía `read_foto` y `_parse_window` confirmando que `TranscriptRead` ya no existe, que `_read_transcript` devuelve directamente `SessionSnapshot` enriquecida (o intacta en "no durable transcript"), y que una ventana con 60 entradas, fechas inválidas, `sequence` decimal/bool, entradas no-mapping y `hasMoreBefore: False` produce exactamente el mismo `SessionSnapshot` con un único parseo de fechas por entrada (falla en `8f78b56f`, pasa en PR5).
2. En `tests/test_lector_closure.py` y `tests/test_lector_turns.py`: pruebas vía `read_foto` cubriendo el helper centralizado uncapped `--cap 0` en los 3 casos: error de cuota truncado con turnos, `CIERRE_ENCARGO:` truncado con turnos y `CIERRE_ENCARGO:` truncado sin clave `turns` (fallback), incluyendo fallo de la relectura `--cap 0` (fail-open para cierre, conservación de la lectura con cap para turnos).
3. En `tests/test_architecture_boundaries.py`: lint AST verificando que `parse_utc_timestamp` se invoca en un solo punto de parseo de entradas en `timbre/transcripts.py` (`_entry_at`) y que `timbre/lector.py` no vuelve a copiar campos de transcript uno a uno.

---

### PR6 (Bloque 1): Unificar recorrido del tick

**Objetivo.** Hacer que `cli._emit_plan` (`timbre detect --state-dir`) y `tick.run_tick` (`timbre tick`) ejecuten exactamente la misma operación en `TickEnv`, logrando equivalencia por construcción.

**Diseño en `timbre/tick.py` y `timbre/cli.py`:**
1. **Operación única `TickEnv.run(...)` en `timbre/tick.py`:**
   ```python
   def run(
       self,
       *,
       read: Callable[[], ReadOutcome] | None = None,
       default_provider: ProviderLookup | None = None,
   ) -> TickReport:
       """Run the full tick sequence once; callers may inject a pre-loaded Foto and provider lookup."""
       with self.lock() as held:
           if not held:
               return self.report("busy")
           if self.load() is None:
               return self.report("state_error")
           self.early()
           outcome_read = self.read() if read is None else read()
           if not isinstance(outcome_read, FotoOk):
               return self.report_stop(outcome_read)
           self.captured_at = outcome_read.foto.captured_at
           self.foto = outcome_read.foto
           self.outlet_for()
           self.ledger.prune(outcome_read.foto.captured_at)
           plan = decide(
               outcome_read.foto,
               self.ledger,
               self.silence,
               self.config,
               default_provider=(
                   self.ao.default_provider
                   if default_provider is None
                   else default_provider
               ),
           )
           outcome = execute(plan, self.ledger, self.outlet, self.tel, self.config)
           self.finish(plan, outcome)
           return self.report(
               "ok",
               ao_version=outcome_read.foto.ao_version,
               hechos_count=plan.hechos_count,
               machine=outcome_read.foto.machine,
           )
   ```
2. **`run_tick(...)` en `timbre/tick.py`:** construye `env = TickEnv.build(...)` y devuelve `env.run()`. Mantiene `run_tick` en ~18 líneas (muy por debajo del tope de 120 líneas de `TestRunTickFitsOnAScreen`).
3. **`_emit_plan(...)` en `timbre/cli.py`:**
   - Conserva el nombre `_emit_plan` (citado en `AGENTS.md`).
   - Construye `TickEnv.build(..., config=TickConfig(detector=..., dry_run=True), now=None)`.
   - Si `args.foto is not None`:
     - Carga primero `foto = _load_foto_file(args.foto)` (capturando `(OSError, json.JSONDecodeError, ValueError)` -> `input_error`, código 1; un archivo de entrada inexistente o corrupto falla rápido antes de abrir `state_dir`). Luego construye `TickEnv` con `machine=foto.machine` (preservando `cli.py:258`, de modo que tanto `remigrated_v1` en `early()` como `state_error` nombren la máquina de la Foto guardada) y llama a `report = env.run(read=lambda: FotoOk(foto), default_provider=lambda _pid, _role: None)`. Si la Foto es válida y `state.json` está corrupto, `env.run()` devuelve `state_error` y `_emit_plan` responde con `_emit_state_error` exactamente como hoy.
   - Si `args.foto is None`, ejecuta `report = env.run()`.
   - Si `report.status == "state_error" and env.error is not None`: devolver `_emit_state_error(env.error, as_json=args.as_json, out=out)` (conservando el formato exacto `{"status": "state_error", "path": ..., "detail": ...}` y `EXIT_STATE_ERROR`).
   - En cualquier otro estado (`ok`, `daemon_offline`, `cli_contract_error`): devolver `_emit_plan_report(args, report, out)`.
   - Eliminar los imports directos de `decide` y `execute` en `timbre/cli.py`.

**Pruebas «falla antes / pasa después» (PR6):**
1. En `tests/test_architecture_boundaries.py`: lint AST `TestOnlyTickEnvRunsATick` que prohíbe a `timbre/cli.py` importar o llamar directamente a `decide` o `execute` (falla en `8f78b56f`, pasa en PR6).
2. En `tests/test_cli.py`:
   - Prueba de equivalencia vía `main(["tick", "--dry-run", ...])` vs `main(["detect", "--state-dir", ...])` verificando que ambos invocan `TickEnv.run` y producen idénticos `status`, `hechos_count` y `actions` (incluyendo estado corrupto, v1 re-migrado, cuota, coordinador ocupado, escalada, contrato roto y AO caído).
   - Prueba con `--foto` guardado + estado v1 verificando que `remigrated_v1` nombra `foto.machine`, que `ao` no se invoca ni una vez (ni `default_provider`) y que `repo_cache.json` no se escribe.

---

### PR7 (Bloque 2): Completar `Plan` y eliminar dispersión de `dry_run`

**Objetivo.** Mover todas las decisiones previas al efecto desde `delivery.py` hacia `decide.py`/`Plan` mediante acciones discriminadas tipadas, eliminar las **8 lecturas de `outlet.rehearses`** en `delivery.py` (y el atributo `rehearses` en `Outlet`), eliminar los `isinstance` evitables sobre `PlannedNotice | DavidAlert` y sustituir `Any` en `Notice.target` por `FactTarget`, sin añadir booleanos y conservando resultados y estado byte a byte.

**Diseño detallado:**

1. **`Notice.target` con tipo explícito (`timbre/decide.py`):**
   - Cambiar `def target(self) -> Any:` por `def target(self) -> FactTarget:` (`Literal["orchestrator", "david"]`).

2. **Acciones discriminadas en `Plan.notices` (`timbre/decide.py`):**
   Reemplazar `PlannedNotice | DavidAlert` por una unión cerrada de 5 dataclasses congelados (`@dataclass(frozen=True, slots=True)`), cada uno exponiendo las propiedades comunes `project_id: str | None`, `kind_label: str`, `fact_key: str` y `ci_edges: tuple[tuple[str, int], ...]` para que el filtro de silencio al inicio del bucle no necesite ningún `isinstance`:
   - **`NotifyDavidAction`:**
     - Campos: `alert: DavidAlert`.
     - Propiedades: `project_id -> alert.project_id`, `kind_label -> alert.kind`, `fact_key -> alert.fact_key`, `ci_edges -> ()`.
   - **`DeferNoticeAction`:**
     - Campos: `notice: Notice`, `orch_id: str`, `event_name: Literal["deferred_active", "deferred_not_idle"]`, `activity: ActivityState`, `reason: Deferral` (`Deferral.ORCH_BUSY`), `ci_edges: tuple[tuple[str, int], ...]`.
     - Decidido 100 % en `decide()` cuando `orch.activity != "idle"`.
   - **`SendNoticeAction`:**
     - Campos: `notice: Notice`, `orch_id: str`, `cid: str`, `message: str`, `keys: tuple[str, ...]`, `spoken_for: tuple[str, ...]`, `anchors: Mapping[str, F1Anchor]`, `ci_edges: tuple[tuple[str, int], ...]`.
     - `cid = fact_client_message_id(notice.fact_key)` y `message = format_notice_message(notice)` ya calculados en `decide()`.
   - **`EscalateNoticeAction`:**
     - Campos: `notice: Notice`, `orch_id: str`, `reason: str` (`"orch_unresponsive_2_alerts"`), `alert: DavidAlert` (con `timbre_keys.escalation(pid, foto.captured_at)` y `escalation_text(foto.machine, pid, projected_streak)` ya construidos en `decide()`), `ci_edges: tuple[tuple[str, int], ...]`, `send_if_streak_moved: SendNoticeAction`.
     - **Invariante clave de exactitud:** en `decide()`, la racha proyectada por proyecto se calcula una sola vez a partir de `ledger.attention.streak(pid)`, poniendo a `0` todo proyecto con `quota_wait_enter` en `quota.events` o con `WakeEvent(outcome="confirmed")` en `wake`. Si `notice.counts_toward_streak` y `projected_streak >= config.max_unanswered_alerts`, `decide()` planifica `EscalateNoticeAction`. El campo `send_if_streak_moved` cubre el único caso dinámico intra-tick: si un `RecoverNoticeAction` anterior del mismo proyecto confirmó entrega en este mismo tick (`pid in self.streak_incremented`), `delivery` ejecuta `send_if_streak_moved` en vez de escalar (idéntico al `pid not in self.streak_incremented` actual de `delivery.py:507`). Cuando dos avisos del mismo proyecto cumplen escalada en el mismo tick, en modo real el primero silencia al proyecto y el segundo cae en `self.outlet.silenced(pid)` (`suppressed_silenced`, 1 sola escalada por proyecto y tick), mientras en ensayo `DryOutlet` no muta `SilenceStore` y anuncia ambos exactamente como hoy.
   - **`RecoverNoticeAction`:**
     - Campos: `notice: Notice`, `orch_id: str`, `cid: str`, `keys: tuple[str, ...]`, `ci_edges: tuple[tuple[str, int], ...]`, `fallback: SendNoticeAction | EscalateNoticeAction`.
     - Si `--recover-only` confirma entrega (o anuncia en ensayo), termina; si falla de forma transitoria (`not cid_not_found and failures < 2`), difiere (`Deferral.RECOVER_TRANSIENT`); si falla de forma definitiva (`cid_not_found or failures >= 2`), olvida las marcas y ejecuta `action.fallback`.
   - Si un aviso destinado al coordinador no encuentra sesión viva en `sessions_by_id`, `decide()` no emite acción (idéntico al `if orch is None: return` de `delivery.py:439`).
   - En `delivery.py`, el despacho usa `match action:` sobre los 5 tipos explícitos (0 llamadas a `isinstance` sobre acciones, 0 booleanos nuevos). Se conserva literalmente la línea `if self.outlet.silenced(pid or ""):` con `pid, kind_label, notice_key` en `delivery.py::notices()` para preservar el test de mutación en `tests/test_replay_proofs.py` (`test_the_f2b_that_outlived_a_silence_is_declared_and_a_leak_is_not`).

3. **Eliminar las 8 lecturas de `outlet.rehearses` en `timbre/delivery.py` y el atributo `rehearses` en `timbre/outlets.py`:**
   `Outlet` (`RealOutlet` y `DryOutlet`) asume la semántica completa de cada efecto externo sin exponer un booleano `rehearses`:

   | # | Lectura actual en `delivery.py` | Operación en `Outlet` (`RealOutlet` vs `DryOutlet`) | Comportamiento exacto conservado |
   | --- | --- | --- | --- |
   | 1 | `deliver_remigrated` (L133) | `outlet.deliver_remigrated(item, at) -> tuple[bool, bool, bool]` | `DryOutlet` devuelve `(False, False, False)` sin anunciar; `RealOutlet` comprueba marcas/cola, envía/encola y devuelve `(notified, queued, deduped)`. |
   | 2 | `nonstandard` (L274) | `outlet.notify_david(alert, at, *, action="notify", precheck=True, once=True) -> NotifyOutcome \| None` | `DryOutlet` anuncia `dry_run_notify_david` (sin filtrar por cola) y devuelve `DRY_NOTIFY` (`delivery` omite `nonstandard_session_activity` cuando `out is None or out.status == "dry"`). `RealOutlet` aplica `say_once`. |
   | 3 | `quota` (L312) | `outlet.notify_quota(notice, at, tel, ts) -> NotifyOutcome \| None` | `DryOutlet` reconoce en memoria (`ack_notice`) y anuncia `dry_run_quota_notify_david`. `RealOutlet` hace `checkpoint()` antes de `ack_notice`, respeta `silenced` (`quota_notice_silenced`), y envía vía `notify_david(..., action="quota_notify", precheck=False, once=False)`. |
   | 4 | `notices` David (L429) | `outlet.notify_david(action.alert, at)` | `DryOutlet` anuncia `dry_run_notify_david` y `david_event` ignora `DRY_NOTIFY`. `RealOutlet` aplica `say_once` y `david_event` emite `notified_david` / `notify_david_failed`. |
   | 5 | `recover` (L469) | `outlet.checkpoint()` + `outlet.send(..., recover_only=True, meta=meta)` | `DryOutlet.checkpoint()` es no-op y `send` emite `dry_run_recover_only` devolviendo `DRY_SEND`; `delivery` retorna `True` cuando `out.status == "dry"`. |
   | 6 | `escalate` (L517) | `outlet.escalate(action, at) -> NotifyOutcome \| None` | `DryOutlet` emite `dry_run_escalated_unresponsive` con `Meta(action="escalation", fact_key=action.fact_key, ...)` y devuelve `DRY_NOTIFY`. `RealOutlet` envía `action.alert`, llama `silence()` + `checkpoint()` y devuelve el resultado. |
   | 7 | `send_notice` (L567) | `outlet.send_notice(action, at) -> SendOutcome` | `DryOutlet` emite `dry_run_ao_send` sin tocar `ledger.marks` y devuelve `DRY_SEND`. `RealOutlet` ejecuta write-ahead `ledger.marks.begin(...)`, `checkpoint()` y `send(...)`. |
   | 8 | `retry_alerts` (L719) | `outlet.retry_alerts(phase, ctx, tel) -> None` | `DryOutlet` es no-op. `RealOutlet` recorre `ledger.alerts.due(phase, ctx)` exactamente igual que hoy (checkpoint antes y después de cada envío o descarte). |

   - `say_once` en `delivery.py` puede conservarse como delegador delgado a `outlet.notify_david(...)` (o moverse a `RealOutlet` manteniendo la importación en `tick.py::_contract_error`, que también pasa a usar `outlet.notify_david(...)` en lugar de bifurcar `elif self.config.dry_run:` en `tick.py:313`).
   - En `timbre/outlets.py`, `rehearses` se elimina de `Outlet`, `_Channel`, `RealOutlet` y `DryOutlet`.

**Pruebas «falla antes / pasa después» (PR7):**
1. En `tests/test_architecture_boundaries.py`:
   - Lint AST `TestNoRehearsesOutsideOutlet` (o prohibición total de `.rehearses` en `timbre/`): verifica que ninguna línea de `timbre/` define ni lee `rehearses` (falla en `8f78b56f` con las 8 lecturas en `delivery.py` + definiciones en `outlets.py`, pasa en PR7).
   - Lint AST comprobando que `delivery.py` no hace `isinstance(..., DavidAlert)` ni `isinstance(..., PlannedNotice)` y que `Notice.target` no está anotado como `Any` (falla en `8f78b56f`, pasa en PR7).
2. En `tests/test_timbre_dispatch.py` y `tests/test_cli.py`:
   - Pruebas sobre `decide(...)` y `run_tick(...)` verificando cada una de las 5 acciones discriminadas (`SendNoticeAction`, `RecoverNoticeAction`, `DeferNoticeAction`, `EscalateNoticeAction`, `NotifyDavidAction`), incluyendo el caso límite intra-tick donde un `RecoverNoticeAction` confirma en un proyecto con racha `== 2` y el segundo aviso del mismo proyecto envía en vez de escalar, y el caso donde el `RecoverNoticeAction` falla con `cid_not_found` y cae al `fallback` (`EscalateNoticeAction`).
   - Verificación en `main(["tick", "--dry-run", ...])` y `main(["detect", "--state-dir", ...])` de 0 escrituras en disco y acciones idénticas.
3. Compuerta definitiva: `tools/replay_diff.py --base 8f78b56f048904ff0067ff6dc4c4883d16af113e --seeds 500 --state-bytes` con **0 diferencias**.

---

## 3. Matriz de fallos completa por frontera

Cada fila cubre una frontera real del sistema y responde por escrito los 5 puntos obligatorios de la política de cambios con riesgo.

### Frontera 1: Lecturas AO y GitHub (`ao status`, `ao project ls/get`, `ao session ls/get` con `--transcript` y `--cap 0`, `ao review ls`, `ao.db` `mode=ro`, `gh pr list`)

1. **Nivel al que se mide cada condición y por qué:**
   - **Global del tick** (`ao status`, `ao project ls`, envolvente de `ao session ls`, 3.º error transitorio por ítem `TRANSIENT_ITEM_LIMIT`): sin el catálogo global de proyectos/sesiones o con el demonio caído/saturado no se puede evaluar ningún proyecto sin inventar ausencias.
   - **Por proyecto** (`ao project get`, `ao session get`, `ao review ls`, ítem ilegible de `session ls` con `projectId` conocido): aísla fallos de un proyecto como `ReadGap(scope=GapScope.PROJECT)` para que los demás proyectos sigan vigilados.
   - **Por sesión / ventana de transcript** (`TranscriptWindow`, `_parse_progress`, `_parse_closure`, `_turn_reply`, `_window_covers_turn`, relectura `--cap 0`): cada sesión tiene su propio transcript y turno abierto; los errores de formato en campos opcionales o entradas sin fecha solo degradan la lectura de esa sesión.
   - **Por repositorio GitHub / PRs de proyecto** (`gh pr list`, `Foto.pr_unreadable_projects()`): un fallo de `gh` o un `GapScope.PRS` congela solo las transiciones de PR/CI y bloquea el cierre `F11` de los proyectos asociados a ese repo, sin detener el resto del tick ni las reglas de trabajadores.
   - **Global solo-lectura de reportes** (`ao.db` en `mode=ro`): si falla, se registra `Foto.reports_error`, se bloquean conclusiones negativas que requieren ver reportes (`F10` y `F11`) y el resto del tick sigue.

2. **Qué pasa ante timeout, 429/500, 401/403 o respuesta vacía/incompleta/truncada/corrupta:**
   - **Timeout o 429/500 o SQLite bloqueada:** `ao.classify` clasifica como `AoFault.TRANSIENT`. En lectura global detiene como `DaemonOffline` (se reintenta en el siguiente tick sin alertas de deriva ni pérdida de estado). En lectura por ítem deja `GapScope.PROJECT` y cuenta contra `TRANSIENT_ITEM_LIMIT` (al 3.º transitorio detiene como `DaemonOffline`). En `gh pr list` marca el repo en `failed_gh_repos` y congela `pr_ci` y `F11`.
   - **401/403:** en lectura global de AO detiene como `DaemonOffline` (acceso rechazado, no marca nada como perdido ni inventa ausencias). En ítem de proyecto deja `GapScope.PROJECT` con `fault="rejected"` (tras 10 min avisa `project_unreadable`). En `gh pr list` agrega el repo a `failed_gh_repos` sin concluir que los PRs se cerraron.
   - **Respuesta vacía, incompleta, truncada o corrupta:** JSON inválido o falta de `transcript` en `ao session get` deja `GapScope.PROJECT` con `fault="contract"` (1 Telegram `cli_drift` por plantilla). Falta de `turns` reintenta ventana de 120 y luego deja turnos en `None` manteniendo `progress` y `closure`. Entradas sin `createdAt` o desordenadas degradan `progress_readable=False` o `last_turn_reply="unknown"` (nunca `F6` ni `F10` falsos). Error de cuota o `CIERRE_ENCARGO:` truncado por `--cap 400` dispara la relectura centralizada `_reread_uncapped` (`--cap 0`, `counted=False`); si la relectura falla, conserva la lectura con cap para turnos y hace fail-open (`None`) para cierre. `gh pr list` con `len == GH_PR_LIST_LIMIT` se trata como fallo del repo (`failed_gh_repos`).

3. **Qué pasa si una pieza dependiente está apagada o falla su lectura:**
   - Demonio AO apagado o binario `ao` ausente: `read_foto` devuelve `DaemonOffline`, el tick emite `daemon_offline`, no muta `state.json` ni `silence.json` y sale con código `0` (en `tick` y en `detect --state-dir`).
   - Binario `gh` ausente o GitHub caído: todos los repos entran en `failed_gh_repos`; `Foto.pr_unreadable_projects()` congela `Baseline.pr_ci` y bloquea `F11`, mientras `F1`, `F6`, `F7`, `F8`, `F9` y `F10` siguen funcionando normalmente.
   - `ao.db` ausente o bloqueada: `_read_pending_reports` devuelve `((), error)` sin abortar el tick; `F10` y `F11` se abstienen de emitir falsos positivos/cierres.

4. **Qué pasa al cambiar de modo, al cerrar el día o al reiniciarse a la mitad sin quedar atorado:**
   - En `dry-run` y `detect --state-dir`, `TickEnv.read` pasa `repo_cache_path=None`, por lo que nunca escribe `repo_cache.json`; con `--foto`, `TickEnv.run` ni siquiera llama a AO ni a `default_provider`.
   - Un reinicio durante `read_foto` no dejó ninguna mutación en `state.json` ni `silence.json`; el siguiente tick repite las lecturas limpiamente. Al cruzar medianoche o cambiar de día UTC, todos los timestamps se normalizan a UTC en `_entry_at` / `parse_utc_timestamp`.

5. **Pruebas concretas sobre entradas públicas reales:**
   - `read_foto`: `tests/test_lector_turns.py`, `tests/test_lector_closure.py`, `tests/test_lector_dead_turn.py`, `tests/test_lector_reports.py`, `tests/test_lector.py::TestTheGhPrListLimit`, `tests/test_ao_client.py::TestOneClassification`.
   - `run_tick`: `tests/test_tick_isolation.py` (hueco por proyecto, 3 transitorios, proyecto ciego 10 min, deriva por plantilla).
   - `detect`: `tests/test_detector_closure.py` y `tests/test_detector_reports.py` (legibilidad unificada de PRs y reportes).

---

### Frontera 2: Escrituras de estado y silencios (`state.json`, `silence.json`, `events.jsonl`, `repo_cache.json`, `timbre.tick.lock`, operación `silence rm`)

1. **Nivel al que se mide cada condición y por qué:**
   - **Por `state_dir` (instancia de máquina):** el lock OS (`timbre.tick.lock`) serializa todos los escritores (`run_tick` y `silence add/rm`) sobre un mismo directorio de estado.
   - **Por archivo atómico (`state.json`, `silence.json`, `repo_cache.json`):** cada escritura pasa exclusivamente por `store.atomic_write_json` (temporal hermano + `flush` + `fsync` + `os.replace`) para que ningún archivo quede truncado.
   - **Por proyecto dentro de `silence rm`:** la transición de quitar silencio acopla `state.json` (`attention.reset` + posible encolado `remigrated_v1`) y `silence.json` (`remove`) bajo el mismo lock y en orden fail-safe `ledger.save` primero, `silence.save` segundo.

2. **Qué pasa ante timeout, 429/500, 401/403 o archivo corrupto/incompleto/permiso denegado:**
   - No hay red en esta frontera; los equivalentes locales son contención de lock (`EACCES`/`EAGAIN`/`EWOULDBLOCK`/`EDEADLK`), permiso denegado / disco lleno (`OSError`) y JSON corrupto o versión desconocida (`StateCorruptionError`).
   - **Contención de lock:** `run_tick` devuelve `status="busy"` (sin tocar estado); `silence add/rm` devuelve `busy` con código `1` sin tocar archivos.
   - **Lock no abrible (permisos/directorio en su lugar):** `OsLock.acquire` propaga `OSError` visible; nunca se disfraza de `busy`.
   - **Disco lleno o `OSError` al escribir:** `atomic_write_text` borra el `.tmp` y propaga el error dejando el archivo destino previo intacto. En `RealOutlet`, `precheck` (`checkpoint()` previo al envío) detiene el envío de Telegrams antes de enviarlos si el disco no acepta escrituras. En `silence rm`, un `OSError` en `ledger.save` deja intacto `silence.json` y no escribe `events.jsonl`; un `OSError` en `silence.save` deja la racha ya en `0` y el proyecto aún silenciado.
   - **Archivo corrupto o versión no soportada (distinta de 1 o 2):** `StateCorruptionError` detiene `run_tick` (`status="state_error"`, 1 Telegram por huella de archivo) y `silence` (`EXIT_STATE_ERROR`) sin sobrescribir el archivo. Un `version: 1` entra como cold start con 1 aviso `remigrated_v1`.

3. **Qué pasa si una pieza dependiente está apagada o falta un archivo:**
   - Si `state.json` no existe al ejecutar `silence rm` (solo existe `silence.json`), `unsilence_project` omite la fase de ledger y guarda `silence.json` normalmente.
   - Si `silence.json` no existe, `SilenceStore.load` devuelve tienda vacía; `silence rm` responde `not_found` sin escribir nada.

4. **Qué pasa al cambiar de modo, al cerrar el día o al reiniciarse a la mitad sin quedar atorado:**
   - En `dry-run` o `detect --state-dir`: `TickEnv.lock()` usa `nullcontext(True)`, `DryOutlet.checkpoint()` y `DryOutlet.silence()` son no-ops y `TickEnv.record` no escribe `events.jsonl`: cero escrituras en disco.
   - Si el proceso muere mientras sostiene `timbre.tick.lock`, el sistema operativo libera el lock de inmediato al cerrarse el descriptor (sin PIDs obsoletos).
   - Si el proceso muere entre `ledger.save` y `silence.save` en `silence rm`, el proyecto permanece silenciado con racha `0` y un reintento converge sin duplicar `remigrated_v1`. Al pasar de 7 días (cierre de días / saltos de reloj), `Marks.prune` poda marcas normales y preserva marcas `sticky`.

5. **Pruebas concretas sobre entradas públicas reales:**
   - `main(["silence", "rm", ...])` + `run_tick`: `tests/test_timbre_dispatch_silence.py` (nueva prueba con fallo inyectado entre escrituras + pruebas existentes de lock y `state.json` ausente), `tests/test_ledger_migration.py` (fallo de escritura en v1 sin evento fantasma + re-migración en `silence rm`).
   - `run_tick`: `tests/test_store.py::TestOsLock`, `tests/test_state_loading.py`, `tests/test_architecture_boundaries.py::TestStateWritesHaveOneHome`.

---

### Frontera 3: Cambio de modo real vs `dry-run` / `detect --state-dir` (Foto viva y `--foto` guardada)

1. **Nivel al que se mide cada condición y por qué:**
   - **Por invocación del tick (`TickConfig.dry_run`):** se decide en un solo punto (`TickEnv`), que elige `RealOutlet` o `DryOutlet`, lock real o nulo, `repo_cache_path` real o `None`, y persistencia en `events.jsonl` o memoria. Ningún otro módulo decide qué es un ensayo (cero `outlet.rehearses` en `delivery.py`).

2. **Qué pasa ante timeout, 429/500, 401/403 o entrada corrupta/incompleta en ensayo:**
   - Con Foto viva en `detect --state-dir` o `tick --dry-run`: los timeouts/429/500/401/403 de AO pasan por el mismo `TickEnv.run` -> `report_stop`: AO caído produce `status="daemon_offline"` con código `0`; contrato roto global produce `status="cli_contract_error"` con código `3` y anuncia `dry_run_notify_david` solo si la clave no fue ya entregada.
   - Con `--foto` inválido o mal formado en `detect --state-dir`: devuelve JSON `input_error` con código `1` sin tocar el estado ni invocar AO.
   - Con `state.json` o `silence.json` corruptos: `tick --dry-run` devuelve `status="state_error"` (sin escribir marcador ni enviar Telegram); `detect --state-dir` devuelve `_emit_state_error` con código `5` (sin escribir nada).

3. **Qué pasa si una pieza dependiente está apagada o falla su lectura:**
   - AO apagado: tanto `tick --dry-run` como `detect --state-dir` ejecutan `env.early()` (emitiendo `remigrated_v1` si el estado en disco es v1) y luego devuelven `daemon_offline` con código `0`, sin enviar nada ni tocar archivos.
   - Con `--foto` guardada y AO apagado: `TickEnv.run(read=lambda: FotoOk(foto), default_provider=lambda _pid, _role: None)` completa el plan sin depender de AO ni de `gh`.

4. **Qué pasa al cambiar de modo, al cerrar el día o al reiniciarse a la mitad sin quedar atorado:**
   - Alternar `tick --dry-run` / `detect --state-dir` con `tick` real en cualquier orden deja cero residuos: `DryOutlet` no crea archivos, no modifica `state.json`, `silence.json`, `events.jsonl` ni `repo_cache.json`, y no muta marcas persistentes.
   - Tras PR6 y PR7, `tick --dry-run` y `detect --state-dir` comparten `TickEnv.run` y `Plan` completo, de modo que una confirmación de despertar, un coordinador ocupado, una escalada o un aviso de cuota se anuncian exactamente igual en ambos modos.

5. **Pruebas concretas sobre entradas públicas reales:**
   - `main(["tick", "--dry-run", ...])` y `main(["detect", "--state-dir", ...])`: `tests/test_cli.py` (`TestDetectReproducesTheDryRunTick`, `TestDetectReproducesAContractStop`, `TestDetectReproducesTheEarlyPhase`, `TestDetectReproducesTheQuotaNotice`, `TestDetectReproducesABusyCoordinator`, `TestDetectReproducesAnEscalation`) más las nuevas pruebas de equivalencia vía `TickEnv.run`.
   - `run_tick` en los 500 escenarios mixtos real/`dry_run` de `tools/replay_diff.py --base 8f78b56f --seeds 500 --state-bytes`.

---

### Frontera 4: Crash, reinicio a mitad de tick y recuperación (`--recover-only`, cola de Telegrams en 3 fases, cortes entre avisos de cuota y escaladas)

1. **Nivel al que se mide cada condición y por qué:**
   - **Por acción externa individual (`ao send` o Telegram):** cada acción real está rodeada por `outlet.checkpoint()` antes (write-ahead o comprobación de disco escribible) y después (confirmación o encolado), de modo que un corte entre dos acciones nunca repite la primera ni pierde la segunda.
   - **Por fase de cola (`AlertPhase.EARLY`, `AFTER_FOTO`, `AFTER_QUOTA`):** cada Telegram reintentado sale de la cola y hace `checkpoint()` en el acto al enviarse o descartarse.
   - **Por episodio de `pending_send`:** `Marks.begin` persiste `pending_send` con el `client_message_id` determinístico antes de invocar `ao send`; en el reinicio, `decide()` planifica `RecoverNoticeAction` para verificar con `--recover-only` antes de reenviar.

2. **Qué pasa ante timeout, 429/500, 401/403 o respuesta incompleta en entrega:**
   - **Fallo en `ao send`:** el `pending_send` queda en `state.json`, se emite `send_error`, se retienen los bordes de CI (`Deferral.SEND_ERROR`) y el siguiente tick intenta `RecoverNoticeAction` (`--recover-only`).
   - **Fallo en `--recover-only`:** si AO responde `cid_not_found` o es el 2.º fallo (`failures >= 2`), `delivery` olvida la marca, hace `checkpoint()` y cae al `action.fallback` (`EscalateNoticeAction` o `SendNoticeAction`). Si es el 1.er fallo transitorio (timeout/5xx), incrementa contador, hace `checkpoint()` y difiere (`Deferral.RECOVER_TRANSIENT`).
   - **Fallo en Telegram (SSH timeout/error):** `RealOutlet.notify_david` encola un `QueuedAlert` en `ledger.alerts` (si no estaba ya en cola) y hace `checkpoint()`. Se reintenta en su fase correspondiente en el siguiente tick.

3. **Qué pasa si una pieza dependiente está apagada o falla su lectura:**
   - Si el coordinador deja de estar `idle` tras un `pending_send`, `decide()` emite `DeferNoticeAction` (`ORCH_BUSY`) en lugar de `RecoverNoticeAction`, esperando a que quede libre.
   - Si el coordinador muere mientras hay un `quota_wait` en cola, `AlertPhase.AFTER_FOTO` retiene el reintento hasta que haya coordinador vivo.
   - Si un proyecto entra en silencio por una escalada en este mismo tick, el bucle de `delivery.notices()` detecta `self.outlet.silenced(pid)` para los avisos restantes del mismo proyecto, retiene sus bordes de CI (`HoldReason.SILENCED`) y emite `suppressed_silenced` (máximo una escalada por proyecto y tick).

4. **Qué pasa al cambiar de modo, al cerrar el día o al reiniciarse a la mitad sin quedar atorado:**
   - Corte antes de la fase de cuota (p. ej. enviando un Telegram de deriva): el libro de cuota nuevo y el `attention.reset` aún no se han escrito; al reiniciar se recalcula la entrada y se aplica el reset junto con el libro.
   - Corte entre dos avisos de entrada de cuota (`proj-a` y `proj-b`): `RealOutlet.notify_quota` hace `checkpoint()` antes de `ack_notice` y después del envío de `proj-a`, dejando `proj-b.notice_pending = True`; el siguiente tick envía solo `proj-b`.
   - Corte tras `RecoverNoticeAction` confirmado en proyecto con `streak >= 2`: el `checkpoint()` de `confirm()` persiste la marca y la nueva racha; si no hubo corte y hay un segundo aviso del mismo proyecto en el mismo tick, `EscalateNoticeAction.send_if_streak_moved` evita la escalada doble intra-tick.
   - Un `dry-run` intercalado tras un corte no altera `pending_send`, ni la cola ni `notice_pending`, y anuncia fielmente la recuperación pendiente (`dry_run_recover_only`).

5. **Pruebas concretas sobre entradas públicas reales:**
   - `run_tick`: `tests/test_timbre_recovery.py`, `tests/test_timbre_dispatch_silence.py` (`test_pending_send_recovers_from_transient_pre_daemon_failure`, `test_a_failed_send_keeps_the_write_ahead_mark`), `tests/test_quota_notices.py` (`TestTwoEntryNoticesAcrossACrash`, `TestTheQuotaResetLandsWithItsBook`), `tests/test_tick.py` (`TestTheThreeAlertPhases`, `TestEveryRetriedAlertLeavesTheQueueAtOnce`, `TestAF2bSurvivesASilence`), y nuevas pruebas en `tests/test_timbre_dispatch.py` para `RecoverNoticeAction -> fallback` y `RecoverNoticeAction confirmado + segundo aviso intra-tick`.

---

### Frontera 5: Máquina de cuota (`timbre/quota.py`, `default_provider`, cadencias y prioridades)

1. **Nivel al que se mide cada condición y por qué:**
   - **Por proyecto dentro de `QuotaBook`:** un corte de cuota o saldo afecta a las sesiones del proyecto, mientras otros proyectos con otros proveedores o fuera de `--only-project` permanecen intactos.
   - **Por turno completado/fallido ordenado por `completed_at`:** los fallos y turnos sanos se ordenan cronológicamente dentro del proyecto para que un turno sano posterior cierre la espera y un incidente nuevo en el mismo tick tome el relevo.

2. **Qué pasa ante timeout, 429/500, 401/403 o error truncado/incompleto/desconocido:**
   - Error de saldo (`insufficient balance`, típico 402): clasificado como `ProviderStopKind.BALANCE` (prioridad máxima 2, cadencia 30 min, nunca promete hora). Solo consulta `default_provider(project_id, role)` cuando el texto del error no nombra proveedor. Si `default_provider` falla por timeout/401/403/offline, devuelve `None` sin abortar el tick ni inventar proveedor.
   - Error de cuota con hora (`reset at ...` parseable en UTC+8 + 2 min de gracia): `QUOTA_WITH_TIME` (prioridad 1, cadencia 15 min tras el primer toque o espera hasta `resume_at`). Si el mensaje vino truncado por `--cap 400`, PR5 lo relee con `--cap 0` antes de que llegue a `quota.step`.
   - Error de cuota sin hora o con hora vencida/ilegible: `UNKNOWN` (prioridad 0, cadencia 15 min). Nunca degrada una espera existente de mayor prioridad (`supersedes`).
   - `QuotaWait.from_dict` ante JSON corrupto por campo: falta `since` o `next_check` inválido descarta la entrada devolviendo `None`; `kind` desconocido degrada según `resume_at`; `seen_turn_ids` no-lista degrada a `(source_turn_id,)` si existe.

3. **Qué pasa si una pieza dependiente está apagada o falla su lectura:**
   - Si un proyecto tiene un `GapScope.PROJECT`, queda fuera de `quota_scope` (`view.allows(pid)` es `False`) y su `QuotaWait` e `ignored_failed_turns` se conservan sin cambios (incluso el orden exacto de la lista `ignored_failed_turns`).
   - Si no hay coordinador vivo, `step` mantiene el bloqueo pero no emite sonda `Q_quota_back` hasta que el coordinador vuelva.

4. **Qué pasa al cambiar de modo, al cerrar el día o al reiniciarse a la mitad sin quedar atorado:**
   - `step`, `after_probes` y `ack_notice` son funciones puras sobre `QuotaWait` inmutable (`frozen=True, slots=True`, `seen_turn_ids: tuple[str, ...]`): un `dry-run` no muta el libro en disco y `book` de entrada nunca se altera en memoria.
   - Al cruzar medianoche (UTC+8 vs UTC / Vancouver), `_parse_resume` convierte con zona explícita y `entry_text` formatea la hora en `America/Vancouver`.
   - Tras un reinicio con una espera ya guardada, `_update_wait` absorbe nuevos `seen_turn_ids`, aplica `supersedes` si sube de prioridad y nunca reenvía `quota_enter` salvo transición a `BALANCE` (`notice_pending=True`). Un turno sano posterior a `wait.since` cierra la espera y retira todos los turnos fallidos anteriores.

5. **Pruebas concretas sobre entradas públicas reales:**
   - `run_tick`: `tests/test_timbre_quota.py`, `tests/test_timbre_quota_replay.py`, `tests/test_timbre_balance.py`, `tests/test_timbre_reports.py::TestQuotaIncidentTransitions`, `tests/test_quota_notices.py`.
   - `step`/`after_probes`/`ack_notice` y round-trip: `tests/test_quota.py` (incluyendo nuevas pruebas de inmutabilidad de `QuotaWait` y tupla `seen_turn_ids`).

---

### Frontera 6: Compatibilidad de claves, CIDs, formato de estado persistente, modelos JSON y funciones públicas

1. **Nivel al que se mide cada condición y por qué:**
   - **Por clave y por CID (`timbre/keys.py`):** cambiar un solo carácter de una clave reenvía alertas ya entregadas en las tres máquinas de producción.
   - **Por archivo persistido (`state.json` v2 y v1, `Foto`/`Hecho` JSON):** las copias en producción y las pruebas golden/replay dependen del esquema exacto y del orden de claves y validaciones.
   - **Por símbolo público (`timbre/__init__.py`, `timbre.cli.main`, `timbre.tick.run_tick`, `timbre.lector.read_foto`, `timbre.detector.detect`, `tools/replay_diff.py`):** consumidores externos, tareas programadas y scripts de verificación importan estas entradas.

2. **Qué pasa ante entrada antigua, corrupta, campos extra o incompatibilidad de versión:**
   - `state.json` v1 en disco: `Ledger.load` inicia en frío conservando marcas/cola/rachas/cuota compatibles y activa un único aviso `remigrated_v1` por huella.
   - `state.json` con versión distinta de 1 o 2 o JSON dañado: `StateCorruptionError`.
   - `Foto`/`Hecho` con campos históricos ausentes: `timbre/codec.py` (sin cambios) aplica los defaults históricos; claves desconocidas se ignoran; tipos erróneos o `bool` por `int` lanzan `ValueError` nombrando campo y tipo.
   - `tools/replay_diff.py` partido en PR1 re-exporta las pruebas declaradas y resuelve `tools/replay_proofs.py` por ruta hermana incluso bajo `python3 -I` y `spec_from_file_location`.

3. **Qué pasa si una pieza dependiente está apagada o no está en `sys.path`:**
   - `tests/test_replay_golden.py` y `tools/replay_diff.py` corren aislados (`python3 -I`) sin depender de instalación editable ni de `PYTHONPATH`.
   - `tests/test_structure.py::TestAgentsMdCitations` detecta de inmediato si mover una clase de prueba o renombrar un símbolo rompe una cita de `AGENTS.md`.

4. **Qué pasa al cambiar de modo, al cerrar el día o al reiniciarse a la mitad:**
   - Ninguno de los 7 PRs cambia el esquema v2 de `state.json` ni el formato de `silence.json`, `events.jsonl` o `Foto`, por lo que cualquier PR es reversible con `git revert` sin migración ni pérdida de memoria de entrega.

5. **Pruebas concretas sobre entradas públicas reales:**
   - `tools/replay_diff.py --base 8f78b56f048904ff0067ff6dc4c4883d16af113e --seeds 500 --state-bytes` (0 diferencias en los 7 PRs).
   - `tests/test_keys.py`, `tests/test_kinds.py`, `tests/test_models_codec.py`, `tests/test_models_codec_aggregates.py`, `tests/test_models_codec_order.py`, `tests/test_models_codec_dead_turn.py`, `tests/test_models_codec_closure.py`, `tests/test_replay_golden.py`, `tests/test_structure.py`, `tests/test_telemetry.py`, `tests/test_architecture.py`, `tests/test_architecture_boundaries.py`.

---

## 4. Compuertas de verificación, neutralidad y despliegue

### Compuertas obligatorias en cada uno de los 7 PRs

1. **Medición antes y después:** reportar en el cuerpo del PR la salida de `python3 tools/medir_codigo.py timbre/*.py` y el conteo máximo de líneas de los archivos tocados (siempre ≤ 1000).
2. **Pruebas «Falla antes / Pasa después»:** pegar la salida real de las pruebas nuevas del bloque fallando sobre el commit base del PR y pasando en la rama.
3. **Suite completa:** `python -m unittest discover -s tests -q` (en Windows: `C:\Python314\python.exe -m unittest discover -s tests -q`) en verde, con 0 archivos > 1000 líneas y `TestAgentsMdCitations` en verde.
4. **Red de reproducción con bytes de estado:**
   ```text
   python3 tools/replay_diff.py --base 8f78b56f048904ff0067ff6dc4c4883d16af113e --seeds 500 --state-bytes
   ```
   Debe terminar con código `0` y `500 semillas, 0 con diferencias no declaradas` (y sin declarar ninguna `expected_diff` nueva).
5. **Neutralidad 100 %:** sin nombres de clientes, sin rutas personales, sin tokens ni secretos en código, planes, commits, fixtures ni reportes (`tests/test_fixtures_neutral.py` en verde).
6. **Revisión por PR:** política estándar de revisión (tope de 3 rondas atendiendo `ai-review` y el revisor asignado juntos; solo P0/P1 reales bloquean; P2 documentados sin frenar el merge; si tras ronda 3 queda un P0/P1 real, 1 relevo fuerte con contexto limpio; nunca mergear con CI rojo o P0/P1 real abierto).

### Auditoría del conjunto y despliegue tras integrar PR1–PR7

1. Antes de desplegar, un modelo distinto al implementador audita el diff acumulado completo `8f78b56f..HEAD` contra este plan y su matriz de fallos.
2. Despliegue sin esperas por tiempo (`rules/orchestrator.md` §Despliegues) en las tres máquinas desde su respectiva carpeta de producción (nunca la carpeta de construcción), comprobando en cada máquina el ensayo `timbre tick --dry-run --json` y dos ticks consecutivos con `status=ok` y `commit=<HEAD>` antes de avanzar a la siguiente máquina.
3. Reversión segura: como ningún PR altera el formato persistido ni las claves, la reversión es `git revert` y repetir el despliegue.

---

## 5. Límites P2 y fuera de alcance

Los siguientes puntos quedan explícitamente fuera del alcance de esta revisión estructural (no bloquean ningún PR):

- **Cambios de política de detección o nuevos tipos de hecho:** no se añade ningún `FactKind`, umbral ni regla nueva en `KINDS` ni en `rules/`.
- **Rediseño de `timbre/codec.py` o `timbre/keys.py`:** ambos módulos ya cumplen su contrato y están cubiertos por caracterización estricta; se conservan intactos.
- **Unificación transaccional entre dos archivos del SO con WAL/SQLite:** `silence rm` resuelve el fallo entre escrituras mediante el orden estrictamente fail-safe `ledger.save` -> `silence.save` bajo `OsLock` conservando los formatos actuales `state.json` y `silence.json` sin introducir un motor transaccional nuevo.
- **Reescritura de `timbre/cli.py::_build_parser` o `timbre/rules.py`:** ya fueron adelgazados en la ola previa y no forman parte de los 7 bloques.
- **Optimización de micro-rendimiento fuera de los índices compartidos:** el objetivo del Bloque 4 es eliminar duplicación de recorridos (`reports_by_session`, `pr_unreadable_projects`), no introducir cachés complejos ni estructuras mutables compartidas entre ticks.
