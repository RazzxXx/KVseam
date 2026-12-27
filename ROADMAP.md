# ROADMAP — MVP & v1.0.0

Doce hitos completados para llevar `toknix` de arena a release `v1.0.0`.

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

## Hito 5 — Física Real de Proveedores + Cura Activa `--heal` + CI Fork-Safe
- [x] Orden real Anthropic (`tools -> system -> messages`), `cache_control` top-level y `RUNNER_OPTIONS_DRIFT` (`SCHEMA_VERSION = 3`).
- [x] Modo opt-in fail-open `--heal` con preservación estricta de breakpoints `cache_control` en Anthropic.
- [x] Resumen Markdown fork-safe en `toknix gate` (`--github-summary`, `--markdown-out`).
- [x] Tests unitarios y E2E en verde (`./tools/gate.sh`).

## Hito 6 — Launch Readiness (`v0.3.0`)
- [x] Live demo autocontenido en `docs/demo/index.html` y workflow `.github/workflows/pages.yml`.
- [x] `README.md` de lanzamiento con benchmarks reales en Ollama `0.40.25` (`qwen2.5:3b`) y snippet CI fork-safe.
- [x] Bump de versión a `0.3.0` y `./tools/gate.sh` en verde.

## Hito 7 — Cobertura Total (Gemini + Contratos 2026) y Seguridad Query-String (`v0.4.0`)
- [x] Soporte nativo Google Gemini (`:generateContent` y `:streamGenerateContent`) + redacción de `?key=` y `x-goog-api-key`.
- [x] Contratos 2026 OpenAI (`prompt_cache_*`), `llama.cpp` (`cache_prompt`, `id_slot`) y metadata de breakpoints Anthropic (`SCHEMA_VERSION = 4`).
- [x] Mock upstream Gemini + reloj TTL configurable y `toknix doctor --provider gemini`.

## Hito 8 — Cerebro Forense 2.0: TTL Expiry, Breakpoint Audit y Simulador Económico (`v0.4.0`)
- [x] `CACHE_TTL_EXPIRED`, `BREAKPOINT_MISCONFIGURED`, `evicted_tokens` y deduplicación sin `SERVER_EVICTION_SUSPECTED` redundante.
- [x] `pricing.py` fechado y simulador económico + TTL `5m` vs `1h` (sin inventar USD en local).
- [x] Integración en `analyze`, `diff`, `simulate`, `report` HTML, `gate` Markdown y `./tools/gate.sh` en verde.

## Hito 9 — Dashboard en Vivo (`proxy --live` + `toknix watch`) y Privacidad (`--redact` + `SECURITY.md`) (`v0.5.0`)
- [x] Modo `--redact` sin texto plano en disco (`.sqlite`, `.sqlite-wal`, `.jsonl`), fail-closed ante errores de redacción (`SCHEMA_VERSION = 5`).
- [x] Dashboard Rich en vivo (`src/toknix/report/live.py`), `toknix proxy --live` con fallback non-TTY y `toknix watch` sobre SQLite WAL.
- [x] `SECURITY.md` con modelo de amenazas, manejo de credenciales y aviso de timing side-channel en slots compartidos (`llama.cpp`).
- [x] Tests de redacción en bytes crudos, live dashboard y `./tools/gate.sh` en verde.

## Hito 10 — Empaque Nivel Referente (`v0.5.0`)
- [x] Metadata completa para PyPI en `pyproject.toml` y workflow seguro de 2 jobs en `.github/workflows/publish.yml` (Trusted Publishing).
- [x] Demo insignia sintética en `docs/demo/index.html` y documentación bilingüe (`README.md`, `README.es.md`, `docs/INSTALL.md`).
- [x] Versión `0.5.0` verificada con `./tools/gate.sh` y `uv build --no-sources`.

## Hito 11 — Motor Forense v1.0 y `toknix audit-claude` (`v1.0.0`)
- [x] `MODEL_SWITCH`, `PARALLEL_COLD_RACE`, `json_path`, telemetría de 5 tipos de token de Anthropic (`ephemeral_5m_input_tokens` / `ephemeral_1h_input_tokens`), `speed`, `cache_salt`, `previous_response_id` y migración SQLite `SCHEMA_VERSION = 6`.
- [x] Blindaje local vs. cloud TTL (sin falsos `CACHE_TTL_EXPIRED` en Ollama local sin `--ttl-seconds`) y precios exactos para escrituras `5m` (`1.25x`) vs `1h` (`2.0x`).
- [x] Auditor offline de solo lectura `toknix audit-claude` (`src/toknix/analyzer/claude_audit.py`) con escaneo recursivo, deduplicación por `requestId`/`message.id`, separación `isSidechain` y desglose de 5 tipos de token.

## Hito 12 — Fricción Cero (`toknix demo`), CI Gate Pro, Healer Quirúrgico y `v1.0.0`
- [x] Generador reutilizable `src/toknix/report/demo.py`, comando `toknix demo` y demo insignia de 8 turnos en `docs/demo/index.html`.
- [x] `toknix gate` con `--fail-on-break`, `--ignore-compaction` y códigos de salida deterministas (`0`, `1`, `2`).
- [x] Extensiones quirúrgicas opt-in `--heal-volatile-system` y `--pin-cache-key` en `healer.py`.
- [x] `docs/COMPARISON.md`, actualización de `SECURITY.md`, `README.md`, `README.es.md` y bump a `1.0.0` con `./tools/gate.sh` y `uv build --no-sources` en verde.
