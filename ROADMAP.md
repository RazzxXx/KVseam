# ROADMAP — MVP

Cuatro hitos cortos para llevar `toknix` de arena a MVP funcional.

## Hito 1 — Modelos + SQLite Store
- [ ] Definir modelos de dominio en `src/toknix/models.py` usando `stdlib` (`dataclasses`).
- [ ] Implementar almacén local SQLite en `src/toknix/store/` con migración inicial mínima.
- [ ] Tests unitarios de persistencia y lectura en `tests/`.
- [ ] `./tools/gate.sh` en verde.

## Hito 2 — Proxy Async Fail-Open + SSE Streaming + TTFT
- [ ] Proxy HTTP/SSE async en `src/toknix/proxy/` (OpenAI Chat, Responses y Anthropic Messages según `docs/PAYLOAD_CONTRACTS.md`).
- [ ] Garantía fail-open: ante errores internos, reenvío intacto de bytes y streaming.
- [ ] Medición de TTFT y captura de metadatos de caché en `store`.
- [ ] Tests con `respx` / ASGI verificando streaming SSE y modo fail-open.
- [ ] `./tools/gate.sh` en verde.

## Hito 3 — Motor Determinista de Causas Raíz + `analyze` / `diff` / `gate`
- [ ] Analizador determinista de prefix caching y tool-schema drift en `src/toknix/analyzer/`.
- [ ] Distinción explícita entre conteo exacto de tokens y estimación.
- [ ] Comandos CLI `analyze`, `diff` y `gate` en `src/toknix/cli/`.
- [ ] Tests con trazas deterministas en `tests/fixtures/`.
- [ ] `./tools/gate.sh` en verde.

## Hito 4 — Reporte HTML Autocontenido + Mock SSE Benchmark Suite
- [ ] Salida Rich en terminal y reporte HTML autocontenido (cero assets externos) en `src/toknix/report/`.
- [ ] Suite reproducible de benchmark con mock SSE documentada en `benchmarks/README.md`.
- [ ] Actualización de `README.md` con quickstart real verificado.
- [ ] `./tools/gate.sh` en verde.
