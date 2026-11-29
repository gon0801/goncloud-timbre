# Copias redactadas del estado de producción

`mac/`, `mini/` y `pc/` son copias de `state.json`, `last_foto.json` y `silence.json`
de las tres máquinas de producción (MacBook Pro, Mac Mini y Gon-PC), leídas en modo
solo lectura el 2026-11-29 y redactadas con `tools/redact_state.py`:

```
python3 -I tools/redact_state.py <state_dir> tests/fixtures/state/<maquina> machine-<maquina>
```

Los ids de proyecto, sesión, turno, reporte, run y SHA son alias estables (`proj-N`,
`sess-N`, `turn-N`, `rpt-N`, `run-N`, `sha-N`, `id-N`); los repos, `owner/repo-N`; la
máquina, `machine-mac`, `machine-mini` o `machine-pc`; todo texto libre, `<redactado>`.
Fechas, números, valores de enumeraciones y tipos de contenedor quedan como estaban, y
`client_message_id` se recalcula desde la clave redactada (`sha256(clave)[:24]`).

Al tomarlas: Gon-PC tenía 256 marcas (9 `cli_drift` y el campo desconocido `nota`), la
Mac Mini 7 y la MacBook Pro 169. `tests/test_fixtures_neutral.py` comprueba que toda
hoja de texto es neutra, que las tres cargan con el código actual y que cada
`client_message_id` corresponde a su clave.
