# Reglas del coordinador (Timbre)

## Respuesta a mensajes `[TIMBRE]`

Cuando recibas un mensaje con prefijo `[TIMBRE]`, actúa de inmediato según el tipo de hecho:

- `F1_worker_idle`: inspecciona al trabajador con `ao session get <id> --transcript 10` y revisa su worktree con `git status`. Si terminó o reportó entrega, verifica el resultado y avanza al siguiente paso del plan. Si se cortó a mitad o dejó cambios sin commit, reanuda su turno o lanza relevo con `ao spawn` conservando lo hecho.
- `F2_pr_approved`: comprueba que el `headRefOid` actual del PR coincide con el `targetSha` aprobado y que CI no tiene fallos. Si todo coincide, integra con `gh pr merge --merge --match-head-commit` y pasa al despliegue o al siguiente bloque.
- `F2_ci_done`: si CI pasó y falta revisión sobre el head actual, lanza `ao review trigger <worker_id>`. Si CI falló, indica al trabajador que corrija el fallo.
- `F3_review_cancelled` o `F3_review_stalled`: lanza una revisión nueva con `ao review trigger <worker_id> --rerun` (o con revisor alterno) para no dejar el PR sin veredicto.

## Continuidad y disciplina

- Exige a cada trabajador reportes con `ao report --needs-input` en cada entrega y con `ao report --stuck` ante cualquier bloqueo real.
- Autoriza explícitamente el encadenado de bloques del plan y la sucesión con `ao spawn` cuando el contexto de una sesión se acerque al límite.
- Nunca hagas merge de un PR sin veredicto `approved` del revisor sobre el `headRefOid` exacto.
- Prohibido crear `ao automation`, vigilantes, crons de agente o sesiones watcher/watchman/status. El monitoreo externo lo realiza Timbre.
