# Fixtures de `ao session get`

Copias derivadas de la respuesta real de Agent Orchestrator 0.15.3 el
2026-11-23, sesión `goncloud-orbit-34`:

- `ao_0153_session_get_20_no_turns.json`: `--transcript 20 --cap 200`.
  Devuelve 30 entradas y **omite** la clave `turns`, porque la ventana no
  cruza un límite de turno.
- `ao_0153_session_get_60_with_turns.json`: `--transcript 60 --cap 200`.
  Devuelve 294 entradas y **sí** trae `turns`, con los dos turnos reales.

Los campos de texto, comandos, contenido de herramientas, rutas, URLs y
nombres de sesión están redactados, y `entries` se recortó a las tres primeras
entradas para no arrastrar el transcript completo al repositorio. La
estructura de la respuesta, los metadatos no sensibles, el recuento de
`returned` y los turnos son los reales. Sirven para probar que un transcript
sin `turns` no tumba el tick y que el reintento con una ventana mayor encuentra
el turno.
