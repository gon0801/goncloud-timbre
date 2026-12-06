# Fixtures de `ao session get`

Copias derivadas de respuestas reales de Agent Orchestrator 0.15.3:

- `ao_0153_session_get_20_no_turns.json`: `--transcript 20 --cap 200`, sesión
  `goncloud-orbit-34` el 2026-11-23. Devuelve 30 entradas y **omite** la clave
  `turns`, porque la ventana no cruza un límite de turno.
- `ao_0153_session_get_60_with_turns.json`: `--transcript 60 --cap 200`, misma
  sesión. Devuelve 294 entradas y **sí** trae `turns`, con los dos turnos reales.
- `ao_0153_session_get_20_hung_turn.json`: el caso del turno colgado
  (`goncloud-orbit-35`, 2026-11-24). Se tomó del volcado real de la sesión
  (`--transcript 500`), recortado a las 20 entradas que había cuando el turno
  llevaba 15 minutos sin producir nada: las 19 últimas del turno colgado más la
  entrada 103, el comentario de revisión que una automatización inyectó a las
  00:49:25Z como mensaje del usuario (`origin: automation`, `role: user`).
  Conserva los identificadores, las horas reales de cada entrada, la secuencia y
  el turno abierto (`state: running`, sin `completedAt`), y reproduce el estado
  que AO mostraba mientras colgaba (`activity: active`). Esa entrada 103 es la
  que hace que el aviso llegue 105 s tarde si el lector cuenta como avance
  cualquier entrada nueva. El volcado original se tomó después del corte, así que
  el turno aparece aquí como estaba en el momento del fallo y no como quedó al
  final.
- `ao_0158_session_get_60_dead_turn.json`: el caso del trabajador que murió sin
  responder (2026-12-05). Copia recortada de `ao session get <session> --transcript
  60 --cap 400 --json`, con AO 0.15.8. Conserva el turno `turn-1` con su estado
  `failed`, sus horas (`requestedAt` y `startedAt` 11:16:15Z, `completedAt`
  11:17:27Z) y el error interno del proveedor, y las entradas 355 a 358 con su
  secuencia, su hora, su `turnId`, su `role` y su `origin`. Son la actividad
  `ao_action` de las 11:03:21Z, dos peticiones `user`/`automation` de las 11:16:15Z
  (una del turno `turn-1`, otra de un turno en cola que se quitó) y una actividad
  `reasoning` de las 11:16:21Z del turno `turn-1`: ninguna respuesta del asistente.
  Quita los turnos y las entradas posteriores, que no existían a las 11:19Z. Es el
  caso que la regla `F10_worker_dead` despierta a los 120 s del fallo.
- `ao_0159_session_get_60_orch_closed.json`: el caso del encargo ya cerrado que
  seguía disparando `F5_stalled_2h` cada 2 h (2026-12-06). Copia recortada y
  redactada de `ao session get <orch> --transcript 60 --cap 400 --json` en AO
  0.15.9. Conserva la forma real del turno de cierre del coordinador (`turn-1`,
  10:01:47Z a 10:02:46Z) y sus cuatro entradas clave (mensaje de entrada,
  actividad `mcp_tool`, actividad `command` y respuesta final del asistente a las
  10:02:21Z con `truncations` `head_tail` de `--cap 400`), declarando el cierre en
  la primera línea (`CIERRE_ENCARGO: ...`). Se empareja en las pruebas con el
  trabajador residual de auditoría `sess-20` (último turno completado a las
  10:01:27Z, `updated_at` previo a `declared_at`, y reporte a las 10:01:10Z) para
  verificar las tres variantes: con cierre (0 F5 y 1 Telegram `F11_project_closed`),
  sin cierre (F5 como antes) y actividad posterior (reapertura automática).

Los campos de texto, comandos, contenido de herramientas, rutas, URLs y nombres
de personas están redactados, pero los contenedores (`content`, `input`,
`locations`, y el resto de listas y objetos) conservan su tipo real. Solo se
redactan sus hojas. Los identificadores de sesión y proyecto se conservan para
que cada fixture sea trazable a su caso. `entries` se recorta para no arrastrar
el transcript completo al repositorio. Los dos primeros sirven para probar que un
transcript sin `turns` no tumba el tick y que el reintento con una ventana mayor
encuentra el turno; el tercero, para probar que un turno abierto sin salida del
trabajador despierta al coordinador.
