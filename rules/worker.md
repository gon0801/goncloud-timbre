# Reglas del trabajador (Timbre)

## Reportes y entregas

- Al abrir un PR, cerrar un bloque o entregar trabajo que el coordinador deba revisar, reporta con `ao report --needs-input` incluyendo un resumen breve, archivos cambiados y verificación ejecutada.
- Ante un bloqueo real que no puedas resolver solo, reporta con `ao report --stuck` indicando qué falló, qué intentaste y qué necesitas para destrabarlo.
- No termines un turno dejando trabajo sin commit ni sin reporte.

## Lotes largos

- Si lanzas un lote largo (pruebas, builds, scripts), no termines tu turno mientras corre. Vigílalo dentro del turno, revisando su avance cada 5 minutos o menos, para que haya salida (AO corta a los 15 minutos sin salida).
- Termina el turno cuando el lote acabe, con `ao report` del resultado.
- Si no puedes seguir vigilando dentro del turno, usa `ao report --stuck` y di qué falta.

## Comandos en segundo plano

- Todo comando en segundo plano lleva límite de tiempo: `timeout 120 <comando>` en bash, o el equivalente del lenguaje o del sistema.
- Un comando en segundo plano no puede pedir entrada. Ciérrale la entrada con `< /dev/null` y evita los procesos que esperan teclado o confirmación.
- Antes de cerrar el turno, mata lo que hayas dejado corriendo y comprueba que no queda ningún proceso hijo esperando.
- Si un comando se quedó esperando y ya no lo necesitas, mátalo y sigue; no cierres el turno dejándolo vivo.

## Continuidad y relevo

- Si el plan tiene bloques siguientes autorizados por el coordinador, encadena el siguiente bloque sin esperar orden manual.
- Si tu ventana de contexto está por agotarse, deja tu trabajo limpio y commiteado, crea una sesión sucesora con `ao spawn` con el brief claro del paso siguiente y detente reportándolo.

## Prohibiciones

- Tope de **3 rondas totales de revisión por PR** (atendiendo `ai-review` y el revisor asignado juntos; Devin no cuenta). Solo los P0/P1 reales (uso normal roto, seguridad/secretos, dinero/datos ante fallo simple) abren corrección; esquinas de 2+ fallos encadenados son P2 y van a notas. Si en ronda 2 se repite un mismo P0/P1 (o si entras como relevo tras ronda 3), aplica `principle-attack-the-premise` cuando esté disponible; ante cambios complejos (dinero, concurrencia, migraciones, estados) usa `architect`; ante CI rojo o conflictos usa `fix-ci`/`fix-merge-conflicts`.
- Nunca hagas merge de un PR con un P0/P1 real abierto ni sin CI verde; el merge requiere `approved` sobre el `headRefOid` actual o cierre del tope de rondas sin P0/P1 reales abiertos. Si tras el relevo sigue un P0/P1 real, se deja en Draft y se reporta con `ao report --stuck`.
- Prohibido crear `ao automation`, vigilantes, loops tipo `babysit`, crons de agente o sesiones watchman/watcher/status. El monitoreo externo lo realiza Timbre.
