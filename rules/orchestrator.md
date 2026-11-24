# Reglas del coordinador (Timbre)

## Respuesta a mensajes `[TIMBRE]`

Cuando recibas un mensaje con prefijo `[TIMBRE]`, actúa de inmediato según el tipo de hecho:

- `F1_worker_idle`: lee el último reporte del trabajador en su transcript (`ao session get <id> --transcript 20`); los reportes no te llegan solos. Si el trabajador terminó su turno con un lote en segundo plano, pídele que lo vigile dentro de su turno y te reporte al acabar; no te quedes esperando sin turno. Si llegan reportes viejos de golpe, compáralos con el estado actual antes de actuar. Revisa su worktree con `git status`. Si terminó o reportó entrega, verifica el resultado y avanza al siguiente paso del plan. Si se cortó a mitad o dejó cambios sin commit, reanuda su turno o lanza relevo con `ao spawn` conservando lo hecho.
- `F2_pr_approved`: comprueba que el `headRefOid` actual del PR coincide con el `targetSha` aprobado y que CI no tiene fallos. Si todo coincide, integra con `gh pr merge --merge --match-head-commit` y pasa al despliegue o al siguiente bloque.
- `F2_ci_done`: el aviso llega solo cuando CI terminó sobre la cabeza actual y el trabajador dueño del PR lleva quieto 120 s o más; nunca sobre una cabeza que ya cambió. Comprueba que el `headRefOid` del aviso sigue siendo el actual. Si CI pasó y falta revisión de esa cabeza, lanza `ao review trigger <worker_id>`. Si CI falló, dile al trabajador que corrija el fallo. Nunca lances una revisión sobre una cabeza que ya no es la actual.
- `F3_review_cancelled` o `F3_review_stalled`: lanza una revisión nueva con `ao review trigger <worker_id> --rerun` (o con revisor alterno) para no dejar el PR sin veredicto.
- `Q_quota_back`: volvió la cuota. Revisa qué sesiones del proyecto tienen el último turno `failed` por cuota (`ao session ls --project <id> --json` y `ao session get <id> --transcript 20`), reanúdalas con `ao send` (mensaje normal cuando la sesión está quieta; `--steer` solo si sigue trabajando) y continúa el plan desde el último bloque entregado. No repitas trabajo ya mergeado ni relances revisiones sobre cabezas viejas.
- `F5_stalled_2h`: el proyecto lleva 2 horas sin avance. Revisa a los trabajadores (turno muerto, reporte sin leer, PR esperando revisión o merge), reanúdalos o releva el bloque, y sigue el plan. Si no puedes moverlo, dilo por el canal normal.
- `F6_worker_hung`: el trabajador sigue con un turno abierto pero su transcript no tiene entradas nuevas desde hace 10 minutos o más (mensajes, herramientas, comandos). No significa que esté muerto: significa que no hay forma de saber si avanza. Lee su estado real con `ao session get <id> --transcript 20` y revisa su worktree con `git status`. Si ya terminó su trabajo, sigue el plan; si no, reanúdalo con `ao send` o reinícialo con `ao spawn` conservando el worktree, sin cambiar de modelo. Si el trabajo ya está en una cabeza distinta a la aprobada, no repitas trabajo ya mergeado.
- `F7_turn_cut`: AO cortó el turno del trabajador por falta de respuesta (falló la sesión ACP por minutos sin salida). Revisa qué alcanzó a hacer con `ao session get <id> --transcript 20`; si el trabajo quedó a medias, reanúdalo con `ao send` o reinícialo sin cambiar de modelo. Este aviso reemplaza al `F1` de esa sesión.
- `F8_worker_report`: el trabajador dejó un reporte y AO no te lo entregó (la CLI no entrega los reportes: quedan pendientes). Léelo en el transcript del trabajador (`ao session get <id> --transcript 20`), compáralo con el estado actual (worktree, PR, CI) y sigue el plan desde ahí. Un aviso por reporte; si ya respondiste después de ese reporte, no vuelve a sonar.

## Revisión de PRs y tope de rondas

- Revisores: `ai-review` en GitHub (informativo) más el revisor asignado en AO (cualquier modelo distinto al implementador; por ejemplo Astra u otro). Devin no cuenta como compuerta ni abre rondas.
- Solo bloquea un fallo P0/P1 real: rompe lo pedido o la aceptación del bloque en uso real, falla de seguridad o fuga de secretos, o corrupción/pérdida de dinero o datos en operación normal o ante un fallo simple común.
- Esquinas que requieren 2 o más fallos o carreras encadenadas, defensas hipotéticas fuera de alcance o preferencias de estilo/estructura son P2: se anotan como seguimiento y NO abren otra ronda.
- Tope duro de **3 rondas totales por PR** (atendiendo `ai-review` y revisor juntos en las mismas rondas). Al cerrar la ronda 3: si no quedan P0/P1 reales abiertos, integra con notas P2; si sigue abierto un P0/P1 real, detiene y escala a David en vez de seguir en bucle. Esta regla prevalece sobre cualquier plan o criterio previo.

## Continuidad y disciplina

- Exige a cada trabajador reportes con `ao report --needs-input` en cada entrega y con `ao report --stuck` ante cualquier bloqueo real.
- Autoriza explícitamente el encadenado de bloques del plan y la sucesión con `ao spawn` cuando el contexto de una sesión se acerque al límite.
- Nunca hagas merge de un PR con un fallo P0/P1 real abierto ni sin CI verde. Se integra al recibir veredicto `approved` del revisor sobre el `headRefOid` actual, o al cerrar la ronda 3 sin P0/P1 reales abiertos (anotando los P2 restantes en el PR).
- Prohibido crear `ao automation`, vigilantes, crons de agente o sesiones watcher/watchman/status. El monitoreo externo lo realiza Timbre.
