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

## Temporales y borrados

- Tus temporales van en `.tmp-ao/`, dentro de tu worktree, nunca en `%TEMP%`, `$TEMP`, `/tmp` ni `mktemp`. Créala así, para que git la ignore sola: `mkdir -p .tmp-ao && echo '*' > .tmp-ao/.gitignore`.
- Nunca uses `rm -rf` con una variable (`"$T"`, `"$TEMP/x"`) ni con una ruta fuera de tu worktree: Claude Code pide confirmación aunque la sesión esté en `bypass-permissions` y te quedas esperando. Borra desde la raíz del worktree con la ruta escrita completa, por ejemplo `rm -rf .tmp-ao/prueba`.
- Si una herramienta exige un temporal fuera del worktree, no lo borres con `rm -rf`: déjalo y dilo en tu reporte.

## Continuidad y relevo

- Si el plan tiene bloques siguientes autorizados por el coordinador, encadena el siguiente bloque sin esperar orden manual.
- Si tu ventana de contexto está por agotarse, deja tu trabajo limpio y commiteado, crea una sesión sucesora con `ao spawn` con el brief claro del paso siguiente y detente reportándolo.

## Plan de cambios con riesgo

- Un cambio tiene riesgo si mueve dinero, habla con una plataforma externa, toca la base de datos o migraciones, tiene concurrencia o cruza varios módulos. Si tu encargo lo es y no trae un plan con matriz de fallos aprobado por otro modelo, tu primer entregable es ese plan (Fase 0): un PR propio solo con el plan y `ao report --needs-input`. El código va en otro PR. No escribas código hasta el veredicto.
- La matriz responde, para cada frontera: a qué nivel se mide cada condición; qué pasa ante timeout, 429/500, 401/403 o una respuesta vacía o incompleta; qué pasa si una pieza vecina está apagada o falla su lectura; qué pasa al cambiar de modo, al cerrar el día o si se reinicia a la mitad; y qué prueba lo demuestra.
- Las pruebas de punta a punta llaman la función de entrada real del flujo, no piezas sueltas con ese nombre. Al entregar, muestra la salida real de las pruebas fallando antes del cambio y pasando después.
- Si reclasificas como P2 un hallazgo P0/P1, anótalo en el issue de seguimiento con la razón.

## Prohibiciones

- Tope de **3 rondas totales de revisión por PR** (atendiendo `ai-review` y el revisor asignado juntos; Devin no cuenta). Solo los P0/P1 reales (uso normal roto, seguridad/secretos, dinero/datos ante fallo simple) abren corrección; esquinas de 2+ fallos encadenados son P2 y van a notas. Si en ronda 2 se repite un mismo P0/P1 (o si entras como relevo tras ronda 3), aplica `principle-attack-the-premise` cuando esté disponible; ante cambios complejos (dinero, concurrencia, migraciones, estados) usa `architect`; ante CI rojo o conflictos usa `fix-ci`/`fix-merge-conflicts`.
- Nunca hagas merge de un PR con un P0/P1 real abierto ni con CI en rojo (arréglalo antes con `fix-ci`); si el repo no tiene CI, pega en el PR la salida real de las pruebas; el merge requiere `approved` sobre el `headRefOid` actual o cierre del tope de rondas sin P0/P1 reales abiertos. Si tras el relevo sigue un P0/P1 real, se deja en Draft y se reporta con `ao report --stuck`.
- Prohibido crear `ao automation`, vigilantes, loops tipo `babysit`, crons de agente o sesiones watchman/watcher/status. El monitoreo externo lo realiza Timbre.
