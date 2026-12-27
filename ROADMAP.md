# ROADMAP — MVP

Cuatro hitos cortos para llevar `toknix` de arena a MVP funcional.

## Hito 1 — Modelos + SQLite Store
- [x] Definir modelos de dominio en `src/toknix/models/` usando `stdlib` (`dataclasses`).
- [x] Implementar almacén local SQLite en `src/toknix/store/` con migración inicial mínima.
- [x] Tests unitarios de persistencia y lectura en `tests/`.
- [x] `./tools/gate.sh` en verde.

## Hito 2 — Proxy Async Fail-Open + SSE Streaming + TTFT
- [x] Proxy HTTP/SSE async en `src/toknix/proxy/` (OpenAI Chat, Responses, Anthropic Messages y Ollama según `docs/PAYLOAD_CONTRACTS.md`).
- [x] Garantía fail-open: ante errores internos, reenvío intacto de bytes y streaming.
- [x] Medición de TTFT y captura de metadatos de caché en `store`.
- [x] Tests con mock KV-cache ASGI verificando streaming SSE y modo fail-open.
- [x] `./tools/gate.sh` en verde.

## Hito 3 — Motor Determinista de Causas Raíz + `analyze` / `diff` / `gate`
- [x] Analizador determinista de prefix caching, tool-schema drift y simulador What-If en `src/toknix/analyzer/`.
- [x] Distinción explícita entre conteo exacto de tokens y estimación.
- [x] Comandos CLI `analyze`, `diff`, `simulate` y `gate` en `src/toknix/cli/`.
- [x] Tests con trazas deterministas en `tests/`.
- [x] `./tools/gate.sh` en verde.

## Hito 4 — Reporte HTML Autocontenido + Mock SSE Benchmark Suite
- [x] Salida Rich en terminal y reporte HTML autocontenido (cero assets externos) en `src/toknix/report/`.
- [x] Comandos `wrap`, `doctor` y `report` en `src/toknix/cli/`.
- [x] Suite reproducible de benchmark con mock/upstream documentada en `benchmarks/README.md`.
- [x] Actualización de `README.md` con quickstart real verificado.
- [x] `./tools/gate.sh` en verde.
