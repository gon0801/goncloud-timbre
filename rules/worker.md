# Reglas del trabajador (Timbre)

## Reportes y entregas

- Al abrir un PR, cerrar un bloque o entregar trabajo que el coordinador deba revisar, reporta con `ao report --needs-input` incluyendo un resumen breve, archivos cambiados y verificación ejecutada.
- Ante un bloqueo real que no puedas resolver solo, reporta con `ao report --stuck` indicando qué falló, qué intentaste y qué necesitas para destrabarlo.
- No termines un turno dejando trabajo sin commit ni sin reporte.

## Lotes largos

- Si lanzas un lote largo (pruebas, builds, scripts), no termines tu turno mientras corre. Vigílalo dentro del turno, revisando su avance cada 5 minutos o menos, para que haya salida (AO corta a los 15 minutos sin salida).
- Termina el turno cuando el lote acabe, con `ao report` del resultado.
- Si no puedes seguir vigilando dentro del turno, usa `ao report --stuck` y di qué falta.

## Continuidad y relevo

- Si el plan tiene bloques siguientes autorizados por el coordinador, encadena el siguiente bloque sin esperar orden manual.
- Si tu ventana de contexto está por agotarse, deja tu trabajo limpio y commiteado, crea una sesión sucesora con `ao spawn` con el brief claro del paso siguiente y detente reportándolo.

## Prohibiciones

- Nunca hagas merge de un PR sin veredicto `approved` del revisor sobre el `headRefOid` exacto.
- Prohibido crear `ao automation`, vigilantes, crons de agente o sesiones watchman/watcher/status. El monitoreo externo lo realiza Timbre.
