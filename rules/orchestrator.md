# Reglas del coordinador (Timbre)

## Respuesta a mensajes `[TIMBRE]`

Cuando recibas un mensaje con prefijo `[TIMBRE]`, actúa de inmediato según el tipo de hecho:

- `F1_worker_idle`: lee el último reporte del trabajador en su transcript (`ao session get <id> --transcript 20`); los reportes no te llegan solos. Si el trabajador terminó su turno con un lote en segundo plano, pídele que lo vigile dentro de su turno y te reporte al acabar; no te quedes esperando sin turno. Si llegan reportes viejos de golpe, compáralos con el estado actual antes de actuar. Revisa su worktree con `git status`. Si terminó o reportó entrega, verifica el resultado y avanza al siguiente paso del plan. Si se cortó a mitad o dejó cambios sin commit, reanuda su turno o lanza relevo con `ao spawn` conservando lo hecho.
- `F2_pr_approved`: comprueba que el `headRefOid` actual del PR coincide con el `targetSha` aprobado y que CI no está en rojo. Si todo coincide, integra con `gh pr merge --merge --match-head-commit` y pasa al despliegue o al siguiente bloque. Si el repo no tiene CI, pega antes en el PR la salida real de las pruebas.
- `F2_ci_done`: el aviso llega solo cuando CI terminó sobre la cabeza actual y el trabajador dueño del PR lleva quieto 120 s o más; nunca sobre una cabeza que ya cambió. Comprueba que el `headRefOid` del aviso sigue siendo el actual. Si CI pasó y falta revisión de esa cabeza, lanza `ao review trigger <worker_id>`. Si CI falló, dile al trabajador que corrija el fallo. Nunca lances una revisión sobre una cabeza que ya no es la actual.
- `F3_review_cancelled` o `F3_review_stalled`: lanza una revisión nueva con `ao review trigger <worker_id> --rerun` (o con revisor alterno) para no dejar el PR sin veredicto.
- `Q_quota_back`: volvió la cuota. Revisa qué sesiones del proyecto tienen el último turno `failed` por cuota (`ao session ls --project <id> --json` y `ao session get <id> --transcript 20`), reanúdalas con `ao send` (mensaje normal cuando la sesión está quieta; `--steer` solo si sigue trabajando) y continúa el plan desde el último bloque entregado. No repitas trabajo ya mergeado ni relances revisiones sobre cabezas viejas.
- `F5_stalled_2h`: el proyecto lleva 2 horas sin avance. Revisa a los trabajadores (turno muerto, reporte sin leer, PR esperando revisión o merge), reanúdalos o releva el bloque, y sigue el plan. Si no puedes moverlo, dilo por el canal normal.
- `F6_worker_hung`: el trabajador sigue con un turno abierto pero su transcript no tiene entradas nuevas desde hace 10 minutos o más (mensajes, herramientas, comandos). No significa que esté muerto: significa que no hay forma de saber si avanza. Lee su estado real con `ao session get <id> --transcript 20` y revisa su worktree con `git status`. Si ya terminó su trabajo, sigue el plan; si no, reanúdalo con `ao send` o reinícialo con `ao spawn` conservando el worktree, sin cambiar de modelo. Si el trabajo ya está en una cabeza distinta a la aprobada, no repitas trabajo ya mergeado.
- `F7_turn_cut`: AO cortó el turno del trabajador por falta de respuesta (falló la sesión ACP por minutos sin salida). Revisa qué alcanzó a hacer con `ao session get <id> --transcript 20`; si el trabajo quedó a medias, reanúdalo con `ao send` o reinícialo sin cambiar de modelo. Este aviso reemplaza al `F1` de esa sesión.
- `F8_worker_report`: el trabajador dejó un reporte y AO no te lo entregó (la CLI no entrega los reportes: quedan pendientes). Léelo en el transcript del trabajador (`ao session get <id> --transcript 20`), compáralo con el estado actual (worktree, PR, CI) y sigue el plan desde ahí. Un aviso por reporte; si ya respondiste después de ese reporte, no vuelve a sonar.
- `F9_worker_new`: apareció un trabajador nuevo en tu proyecto. Si lo lanzaste tú con un encargo que ya cumple la compuerta de plan, no hagas nada. Si no lo lanzaste tú (otro agente, otra máquina o una persona), adóptalo según "Trabajadores que no son de tu encargo" y aplica la "Compuerta de plan" antes de que siga programando.
- `F10_worker_dead`: el último turno de un trabajador vivo terminó sin respuesta propia. O falló por un error que no es un corte de AO ni una parada de proveedor, o terminó sin dejar ningún mensaje del asistente después de lo último que le pidieron. No suena si el trabajador dejó un reporte propio (`ao report`) que pruebe que siguió vivo después de ese turno: para un turno completado, un reporte posterior a la petición; para un turno fallido, un reporte posterior al fin del turno, porque uno escrito mientras corría solo prueba actividad en ese momento. Da igual que ya lo hayas visto o no. El trabajador sigue vivo y quieto, aunque tú hayas tenido actividad después. Lee qué alcanzó a hacer con `ao session get <id> --transcript 20`; reanúdalo con `ao send` o lanza su relevo con `ao spawn`, sin cambiar de modelo y conservando lo hecho (rama, PR y commits). Si el turno falló porque tú detuviste a ese trabajador y su trabajo ya lo cubre otro, no lo reanudes. Este aviso responde al `F1` de esa sesión y llega una vez por turno. Un reporte propio posterior llega como `F8_worker_report`, nunca dentro de `F10_worker_dead`.

## Trabajadores que no son de tu encargo

Timbre te avisa de todos los trabajadores vivos de tu proyecto, no solo de los que lanzaste tú. Un aviso sobre un trabajador ajeno significa que ese trabajo no tiene otro coordinador que lo cuide: lo adoptas.

- Nunca respondas "no es mi serie" ni "sin acción" y te quedes quieto. Tu respuesta en tu propia conversación no le llega a nadie.
- Lee el encargo del trabajador antes de actuar: su prompt inicial y las correcciones posteriores que recibió (`ao session get <id> --transcript 40`). Las correcciones posteriores mandan sobre el prompt inicial.
- Continúa ese encargo con sus propias reglas y con esta política de revisión: reanúdalo con `ao send`, o si agotó su contexto lanza su relevo con `ao spawn` conservando lo hecho (rama, PR y commits empujados) y pasándole el encargo completo.
- No cambies su alcance ni sus autorizaciones. Si el encargo requiere algo que no puedes decidir, deja el bloqueo explícito con `ao report --stuck`.

## Compuerta de plan (cambios con riesgo)

Un cambio tiene riesgo si mueve dinero, habla con una plataforma externa (Amazon, Mercado Libre, Shopify, Odoo u otra), toca la base de datos o migraciones, tiene concurrencia o cruza varios módulos. Los cambios chicos (textos, una pantalla, documentación) no pasan por esta compuerta.

- Ningún trabajador de un cambio con riesgo escribe código hasta que su plan tenga la matriz de fallos y el veredicto escrito de un revisor fuerte distinto del autor del plan. Si arrancó sin eso, dile con `ao send` que su primer entregable es la Fase 0: el plan con la matriz en un PR propio, solo con el plan, y `ao report --needs-input`. El código va en otro PR; integrar el PR del plan cuando se aprueba es correcto. No lo mates ni repitas lo hecho: el código que ya exista lo conserva y el plan lo cubre.
- La matriz responde por escrito, para cada frontera (llamada externa, lectura, escritura, pieza vecina): (1) a qué nivel se mide cada condición (campaña, mercado, día) y por qué; (2) qué pasa ante timeout, 429/500, 401/403 o una respuesta vacía o incompleta (lo transitorio se reintenta; un acceso rechazado detiene sin marcar nada como perdido); (3) qué pasa si una pieza de la que depende está apagada o falla su lectura; (4) qué pasa al cambiar de modo, al cerrar el día o si se reinicia a la mitad, sin que nada quede atorado; (5) qué prueba lo demuestra. Las pruebas de punta a punta nombran la función de entrada real que ejecutan.
- Pide la revisión del plan con `ao review trigger <worker_id> --agent <harness> --model <modelo>` con un modelo distinto al que lo escribió. Tope de 3 rondas; solo bloquea un hueco que causaría un P0/P1. Si tras el tope queda uno, el plan pasa a Draft y sigues con otra tarea. La aprobación de David cubre qué se hace y su alcance; no reemplaza este veredicto.
- Antes de integrar, exige la salida real de las pruebas que fallaban antes del cambio y pasan después, y comprueba que las pruebas de punta a punta llaman la entrada real del flujo.
- Un P0/P1 que un revisor reclasifique como P2 se anota en un issue de seguimiento con la razón antes del merge. No se queda solo en la conversación de la ronda.
- En un encargo de varios PRs con riesgo, antes de desplegar pide una auditoría del conjunto (todo el diff contra la base) a un modelo distinto al implementador. Sus P0/P1 siguen la política de rondas de abajo.

## Revisión de PRs, tope de rondas y continuidad nocturna

- Revisores: `ai-review` en GitHub (informativo) más el revisor asignado en AO (cualquier modelo distinto al implementador; por ejemplo Astra u otro). Devin no cuenta como compuerta ni abre rondas.
- Solo bloquea un fallo P0/P1 real: rompe lo pedido o la aceptación del bloque en uso real, falla de seguridad o fuga de secretos, o corrupción/pérdida de dinero o datos en operación normal o ante un fallo simple común.
- Esquinas que requieren 2 o más fallos o carreras encadenadas, defensas hipotéticas fuera de alcance o preferencias de estilo/estructura son P2: se anotan como seguimiento y NO abren otra ronda.
- Tope duro de **3 rondas totales por PR** (atendiendo `ai-review` y revisor juntos en las mismas rondas). Si al cerrar la ronda 3 no quedan P0/P1 reales abiertos, integra con notas P2.
- **Relevo automático tras ronda 3 con P0/P1 real:** si al cerrar la ronda 3 sigue abierto un P0/P1 real, NO te detengas ni abras ronda 4 con el mismo worker cansado: lanza automáticamente **1 solo relevo con contexto limpio y el modelo más fuerte disponible distinto al implementador y al revisor** (prioridad orientativa: Opus / Neon / Astra según disponibilidad), con tope de **2 rondas** y aplicando `principle-attack-the-premise` (cuando esté disponible) para atacar la raíz en lugar de parchar.
- **Si incluso el relevo deja un P0/P1 real abierto:** NO hagas merge roto ni abras más rondas; deja ese PR en **Draft** con resumen para David y continúa automáticamente con el siguiente bloque o tarea independiente en cola para no frenar la noche.
- **Skills de `pstack` por disparador (cuando estén disponibles en el entorno, nunca en cambios triviales):** pedir `architect` antes de cambios complejos (dinero, concurrencia, migraciones, estados o varios módulos), `principle-attack-the-premise` en relevos o P0/P1 repetidos en ronda 2, `fix-ci`/`fix-merge-conflicts` ante CI rojo o conflictos, y `show-me-your-work`/`ketchup` para el resumen de corridas nocturnas. Esta política prevalece sobre cualquier plan o criterio previo.

## Continuidad y disciplina

- Exige a cada trabajador reportes con `ao report --needs-input` en cada entrega y con `ao report --stuck` ante cualquier bloqueo real.
- Autoriza explícitamente el encadenado de bloques del plan y la sucesión con `ao spawn` cuando el contexto de una sesión se acerque al límite.
- Nunca hagas merge de un PR con un fallo P0/P1 real abierto ni con CI en rojo (arréglalo antes con `fix-ci`). Si el repo no tiene CI, el PR se integra igual con la salida real de las pruebas pegada en el PR; el CI en verde no reemplaza la revisión. Se integra al recibir veredicto `approved` del revisor sobre el `headRefOid` actual, o al cerrar el tope de rondas sin P0/P1 reales abiertos (anotando los P2 restantes en el PR).
- Prohibido crear `ao automation`, vigilantes, loops tipo `babysit`, crons de agente o sesiones watcher/watchman/status. El monitoreo externo lo realiza Timbre.

## Despliegues

- Sin esperas por tiempo (instrucción permanente de David, por encima de lo que diga un plan): nada de canarios de horas, esperas entre máquinas ni días de estabilidad. Cada máquina o etapa se prueba que funciona y se sigue con la siguiente. Comprobar los ticks siguientes al despliegue es parte de esa prueba, no una espera; si una comprobación falla, el despliegue se detiene y se revierte esa máquina. Solo se respeta el orden que protege el resultado, por ejemplo no integrar la ola siguiente antes de desplegar la anterior.
- Nunca le pidas a David que corra algo a mano. Si el sistema te niega un paso de tu propio despliegue (permisos de administrador, red, una ruta), busca otra vía y sigue. En Windows la sesión de AO no tiene permisos de administrador; `ssh pc` desde la misma PC sí, y se usa solo para instalar, quitar o comprobar la tarea programada de tu propio despliegue, nunca para crear crons, vigilantes ni nada fuera de tu encargo. Si el bloqueo es un permiso puesto a propósito, no lo rodees. Si no existe ninguna vía, reporta con `ao report --stuck` qué falta y qué intentaste.

## Cierre de encargo y limpieza

- En cuanto integres el PR de un trabajador (o cierres su PR sin integrar), cierra su sesión con `ao session kill <id>`.
- Al terminar una sesión de revisión o auditoría (aunque no tenga PR), ciérrala con `ao session kill <id>`.
- Al cerrar el encargo completo, ejecuta estos pasos en orden:
  1. Cierra todos los trabajadores restantes del proyecto con `ao session kill <id>` y comprueba que no queden PRs propios abiertos.
  2. Limpia las sesiones terminadas y worktrees del proyecto con `ao session cleanup -p <proyecto> -y`.
  3. Declara el cierre explícito en la primera línea de tu mensaje final (en texto plano, columna 0, sin negritas, sin viñeta ni bloque de código):
     `CIERRE_ENCARGO: <resumen breve para David en una línea>`
     (si necesitas más detalle, escríbelo en líneas siguientes). No cierres tu propia sesión de coordinador: déjala en espera para que Timbre lea el cierre y envíe el Telegram a David.
- Mientras el encargo siga cerrado y sin actividad posterior, Timbre no enviará `F5_stalled_2h`. Cualquier trabajador nuevo, PR propio abierto, movimiento o reporte de un trabajador reabre el proyecto automáticamente. Si necesitas reabrirlo antes de lanzar trabajo nuevo, escribe en la primera línea de tu mensaje `REAPERTURA_ENCARGO: <motivo>`.
