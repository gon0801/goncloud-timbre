# Plan: adelgazar y desenredar timbre tras el rediseño

Autor: Claude Opus 5.5, a partir de la auditoría `thermo-nuclear-code-quality-review` de `main` en `9bc1878`
(2026-11-30). Encargo de David: "lánzalo igual y ve si se puede adelgazar mucho el código".

## 0. Punto de partida (medido)

`python3 tools/medir_codigo.py timbre/*.py` sobre `9bc1878`: **total 11 219 | código 8 907 | docs+comentarios 893 |
en blanco 1 419**. Antes del rediseño (`c46fabe`): total 8 882 | código 7 607.

El código real creció 17 %. La mayor parte es el estado tipado con dueño único (ledger, marcas, línea base, libro de
cuota), que trae su propia conversión a JSON: **813 líneas** de `to_dict`/`from_dict`/`_require_*`, 344 de ellas en
`models.py`. Código muerto real: unas 20 líneas.

Lo que la auditoría leyó completo: `lector.read_foto` y `decide.py` líneas 589-990. El resto se midió (mapa de
funciones, búsquedas de muerto, serialización y textos) sin leerse línea por línea: el PR6 de este plan lo cubre.

## 1. Meta

- **Código real ≤ 8 000 líneas** (−907, −10 %), medido con `tools/medir_codigo.py`. Es una meta, no un permiso: ningún
  recorte que cambie el comportamiento cuenta.
- Ninguna función de más de 100 líneas; ningún archivo de más de 900.
- Cada PR dice en su descripción las líneas de código antes y después.

## 2. Regla que no se negocia

Ningún PR cambia lo que Timbre hace: envíos, claves, `client_message_id`, textos, Telegrams, silencios y forma del
estado. Lo prueban, en cada PR:

- `python -m unittest discover -s tests -q` en verde (CI en los tres entornos);
- `python3 tools/replay_diff.py --base <commit del que parte el PR> --seeds 500 --state-bytes` con **0 diferencias**
  y sin ninguna `expected_diff` nueva. `--state-bytes` compara el `state.json` completo, no la proyección de
  `tests/replay/harness.py` (`project_state`), que omite `baseline` (con `pr_ci` y `cuts`), `f1_anchors` y
  `unreadable_since`: sin ese flag una limpieza que pierda `Baseline.pr_ci` o un corte al serializar puede dar
  0 diferencias y perder un F2b o un F7 tras un reinicio;
- `tests/test_replay_golden.py` sin cambios en `tests/replay/golden/`;
- pruebas de round-trip completo de ida y vuelta del contenido persistente (`Ledger.to_dict`/`from_dict` y
  `Baseline.to_dict`/`from_dict`): `baseline` con `pr_ci` y `cuts`, `f1_anchors` y `unreadable_since` vuelven
  idénticos, y su carga tolerante (JSON mal formado por campo, claves desconocidas, versión v1) degrada como hoy.
  Las añade el PR que toque esa frontera (PR3, PR5 y PR6) si aún no existen.

Las pruebas que cambian solo pueden cambiar el import o el nombre de lo que movieron; ninguna aserción se debilita.

## 3. PRs, en orden

**PR1: `read_foto` por pasos y cliente de GitHub.** `read_foto` (353 líneas) mete siete pasos en una función, repite
tres veces "si `leave_gap` devolvió parada, devuélvela" (lector.py:718, 803 y 846), repite la validación de
sobre-lista (`projects`, `data`) y
llama a `gh` a mano mientras AO pasa por `AoClient`. Además calcula ahí la pertenencia de PRs (`live_project_ids`,
`active_worker_project_ids`, `terminated_orch_timestamps`, `pr_owners`), que no es lectura.
Forma: un lector con un paso por método y una sola salida por parada (excepción interna que `read_foto` convierte en
`DaemonOffline`/`CliContractError`); `GhClient.open_prs(repo)` en `guard.py` o `ao.py` con su clasificación de fallos;
`PrOwnership.of(sessions, reviews)` junto a `_parse_gh_prs`. `read_foto` ≤ 70 líneas.

**PR2: un solo módulo de textos.** Los textos en español no viven en cuatro sitios: están en `decide.py` (106 líneas:
avisos de David, deriva, proyecto ciego, re-migración, actividad rara), `quota.py` (`entry_text`, `probe_summary`, 73),
`detector.py` (resúmenes, 46), `delivery.py:536-540` (escalada), `tick.py:206-209` (estado corrupto) y
`tick.py:313-321` (contrato roto) y `rules.py:333-335` (aviso de reglas). `report_text.py` no tiene textos en español:
es la vista `clave=valor` en inglés y se queda fuera; si se toca, es como vista, no como texto. Se juntan en
`timbre/texts.py` sin cambiar un carácter, y con ellos el aviso «Contrato roto…» que hoy se escribe en
`decide.py:456` y otra vez en `tick.py:313` (la red no lo detecta porque el texto no cambia). `decide.py` queda por
debajo de 900.

**PR3: un concepto, un sitio, en `decide.py`.**
- La actividad "rara" (`("waiting_input", "unknown")`) se escribe en `plan_nonstandard` y otra vez en `decide`; pasa a
  `SessionSnapshot.is_nonstandard`.
- `plan_unreadable` declara `tuple[tuple[UnreadableNote, ...], ...]` y devuelve notas, ids que empiezan e ids que se
  limpian: devuelve un tipo con nombre.
- Los bordes de CI retenidos tienen tres formas (`detection.held_ci`, `Plan.ci_holds`, las deferrals de `delivery`) que
  se juntan en `kept_ci`; pasan a un solo valor que viaja por el tick.
- `NonstandardNote` y `WakeEvent` se construyen duplicados en dos ramas cada uno: una sola construcción.

**PR4: restos y CLI.** Quitar las re-exportaciones de compatibilidad (`delivery.py:28`, `lector.py:34`) importando
del módulo canónico; quitar lo que no usa nadie (candidatos por nombre: `store.save_last_foto`,
`Ledger.pending_cut`, `Ledger.cuts_items`, `QuotaBook.set_answered`; confirmar cada uno con grep en `timbre/`,
`tools/` y `tests/` antes de borrar); `cli._build_parser` (224 líneas) pasa a una tabla de subcomandos con padres
comunes, y `main` (134) y `_handle_silence` (108) bajan de 100.

**PR5: conversión a JSON (medir y decidir).** Medir un convertidor tipado común para dataclasses congeladas (≈ 80
líneas) frente a las 344 líneas escritas a mano de `models.py`. Antes de integrarlo tienen que existir pruebas de
caracterización por dataclass de `to_dict`/`from_dict` en `models.py` (`ProjectInfo`, `TurnSnapshot`,
`ProgressSnapshot`, `PendingReport`, `SessionSnapshot`, `ReviewSnapshot`, `PrSnapshot`, `ReadGap`, `Foto`, `Hecho` y
el resto) que fijen: defaults históricos, anidación, `bool` frente a `int`, JSON mal formado por campo, valores fuera
del `Literal`, campos desconocidos y mensajes que conserven campo y tipo. Las pruebas existentes cubren algunos
round-trips y los enums inválidos de `Hecho`, pero no toda la aceptación/rechazo de las demás dataclasses. Se integra
solo si, con esa evidencia verde: baja al menos 150 líneas, los mensajes de error de forma siguen diciendo campo y
tipo, y `from_dict` sigue rechazando lo que hoy rechaza. La degradación a "unknown" vive en
`lector.parse_session_item` y no se toca. Si la evidencia no resulta viable o no baja al menos 150 líneas, prevalece
el criterio de no integrar: el PR se cierra con la medición escrita y no cuenta como fallo.

**PR6: segunda pasada sobre lo no leído.** Un trabajador lee completos `quota.py` (`_advance_wait` 100, `QuotaWait`
99), `delivery.py` (`_Delivery` 486), `models.py`, `ledger.py`, `baseline.py`, `marks.py`, `outlets.py`,
`transcripts.py` y el resto que §0 solo midió: `tick.py`, `guard.py`, `ao.py`, `rules.py`, `store.py`,
`autostart.py`, `keys.py`, `reports.py`, `source.py` y `__init__.py`, buscando duplicados, envoltorios que no aportan
y ramas especiales, y aplica los recortes que mantengan la red en 0. Como toca `ledger.py`, `baseline.py`,
`marks.py` y `quota.py`, PR6 entra en la frontera de estado persistente y de reinicio a mitad de tick de §4. Si con
los PR1-PR6 el código sigue por encima de 8 000, el último reporte dice qué falta y por qué no se recortó.

## 4. Matriz de fallos

Ningún PR añade fronteras: AO, `gh`, `ao.db`, ssh/Telegram y los archivos de estado se leen y escriben igual. Por eso
la matriz de `docs/plans/2026-11-29-rediseno/plan.md` §6 sigue vigente sin cambios, y cada PR la conserva así:

| Frontera | Lo que el PR podría romper | Qué lo prueba |
| --- | --- | --- |
| AO CLI, lecturas globales y por proyecto (PR1) | que una parada (OFFLINE, contrato, tercer transitorio) deje de parar, o que un hueco de proyecto pare el tick | `tests/test_tick_isolation.py`, `tests/test_lector*.py`, `tests/test_ao_client.py` sin cambiar aserciones |
| `gh pr list` (PR1) | límite de 200, JSON inválido o fallo dejan de ser hueco del repo | `tests/test_lector.py::TestTheGhPrListLimit` y la red |
| Textos (PR2) | un carácter distinto en un aviso | red con 0 diferencias y `tests/test_detector_reports.py::TestTheCoordinatorReadsSpanish` |
| Estado persistente (PR3, PR5, PR6) | que cambie la forma de `state.json`, lo que `from_dict` acepta, o que se pierda al serializar `baseline` (`pr_ci`, `cuts`), `f1_anchors` o `unreadable_since` | `--state-bytes` sobre 500 semillas (`state.json` completo), round-trips de `Ledger`/`Baseline` y su carga tolerante, `tests/test_ledger.py`, `tests/test_baseline.py` y la red |
| Reinicio a mitad de tick | igual que hoy: ningún PR toca el orden de acciones ni `checkpoint()`; un corte entre dos acciones externas no pierde ni duplica un aviso | las pruebas reales de corte que ya existen: `tests/test_timbre_recovery.py`, `tests/test_quota_notices.py::TestTwoEntryNoticesAcrossACrash`, `tests/test_quota_notices.py::TestTheQuotaResetLandsWithItsBook` y `tests/test_tick.py::TestEveryRetriedAlertLeavesTheQueueAtOnce`; si PR6 mueve una frontera de `checkpoint()`, añade la prueba de corte correspondiente |

Las rutas de prueba de la matriz anterior se leen con los módulos de hoy: `_read_pending_reports` vive en `reports.py`
y su prueba en `tests/test_lector_reports.py`.

Timeout, 429/500, 401/403 y respuestas vacías siguen clasificados por `ao.classify` y `AoClient`; el PR1 da a `gh` la
misma clasificación que ya tenía en `read_foto`, sin cambiarla.

## 5. Despliegue

Igual que la ola 3, sin esperas por tiempo (`rules/orchestrator.md` §Despliegues): al integrar todos los PRs, una
auditoría del diff acumulado por un modelo distinto al implementador; luego Mac Mini, MacBook Pro y Gon-PC, cada una
con ensayo en sombra sin diferencias y dos ticks `status=ok` con el commit correcto antes de la siguiente. Ningún PR
cambia el esquema, así que la reversión es `git revert` y repetir el despliegue.
