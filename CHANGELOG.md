# Changelog

All notable changes to **KVSeam** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-12-28

### Security Hardening
- **Path traversal & origin-boundary enforcement (`proxy/app.py`):** Validate both `request.scope["path"]` and `request.scope.get("raw_path")` across iterative percent-decoding rounds, rejecting `..`, `%2e%2e` (including double encoding), backslashes `\`, `//`, and control characters with HTTP `400`. Enforce strict `httpx.URL` scheme/host/port/userinfo/prefix boundaries against `upstream_url`.
- **Upstream scheme validation & non-loopback warning (`proxy/app.py`, `cli/main.py`):** Accept only `http`/`https` upstream URLs with non-empty host (`validate_upstream_url`); emit an explicit `WARNING:` on `stderr` when `--host` is outside loopback (`127.0.0.1`, `localhost`, `::1`).
- **Complete `--redact` leak closure (`proxy/app.py`, `models/redaction.py`, `cli/main.py`):** Strip `user:pass@` userinfo and redact sensitive (or all, under `--redact`) query parameters in `sessions.upstream_url`, startup banners, `--live` target labels, and HTTP `502` error details. Expanded `_SENSITIVE_QUERY_PARAMS` with `password`, `passwd`, `jwt`, `bearer`, `authorization`, `sig`, `signature`, `x-api-key`, `client_secret`, and `session`. Switched `runtime_options` redaction from blocklist to explicit scalar/enum allowlist (`options.num_ctx`, `options.num_gpu`, `cache_prompt`, `id_slot`, `speed`, `effort`, `prompt_cache_retention`); all other keys/shapes are SHA-256 hashed.
- **SQLite file permissions & lazy init locking (`store/sqlite_store.py`, `proxy/app.py`):** Apply `os.chmod(..., 0o600)` on POSIX to `.sqlite`, `.sqlite-wal`, and `.sqlite-shm` files on initialization and sidecar creation, and guard `_ProxyRuntime.get_store()` and store closing with `threading.Lock`.
- **Terminal escape sanitization & safe Rich markup (`report/terminal.py`, `report/live.py`, `cli/main.py`):** Added `sanitize_terminal_text` to strip CSI, OSC, DCS/SOS/PM/APC, 2-byte ESC sequences, and C0/DEL/C1 controls (including lone `\r`) while keeping `\n` and `\t`. Applied `rich.markup.escape()` exclusively on Rich markup interpolations (never on `rich.text.Text` objects) while leaving `--json` outputs unchanged.

### KV-Cache Math & Telemetry Accuracy
- **Honest eviction accounting (`analyzer/diagnostics.py`):** Resolve `INTERLEAVED_REQUEST_EVICTION` denominators using the real ancestor turn referenced by `rep.compared_to_seq_num` and exclude turns with `evicted_tokens > 0` or `INTERLEAVED_REQUEST_EVICTION` from `reused_prefix_tokens`. Preserved JSON key `prefix_reuse_rate` for backwards compatibility while separating **Theoretical Prefix Overlap** and **Backend Cache Hit Rate** across CLI, HTML, live dashboard, and Markdown outputs.
- **Accurate tokenizer provenance label (`report/html.py`):** Renamed `"exact tokenizer"` to `"tiktoken (canonical prefix)"`.
- **Backend-grounded cost estimation (`analyzer/simulator.py`):** Compute `est_actual_cost_usd` via `calculate_turn_input_cost_usd(...)` for every turn with backend cache telemetry (`cached_tokens` or `cache_creation*`), capturing evictions and `1.25x` write surcharges; fall back to theoretical overlap only when backend cache telemetry is absent.
- **`kvseam gate --min-backend-hit-rate` (`cli/main.py`, `report/markdown.py`):** Added optional `--min-backend-hit-rate` threshold that fails explicitly when backend cache telemetry is missing. Both ratios are displayed in gate output, with a warning whenever `total_evicted_tokens > 0` and `--fail-on-break` is not set.
- **Unpriced turns & streaming reads in `kvseam audit-claude` (`analyzer/claude_audit.py`):** Removed the implicit fallback to `"claude-sonnet-4"` when `model` is missing (tracking `unpriced_turns` instead of fabricating USD cost) and replaced `read_text().splitlines()` with streaming line-by-line iteration using `errors="replace"`.

### Proxy & CLI Resilience
- **Mid-stream SSE error & cancellation persistence (`proxy/app.py`):** Catch `httpx.TimeoutException`, `(httpx.StreamError, httpx.TransportError)` (including `httpx.RemoteProtocolError`), `asyncio.CancelledError`, and `GeneratorExit`, recording the failure in `proxy_error` and shielding `aclose()` and `_persist_turn()` with `asyncio.shield` so aborted streams are never stored as clean `200` turns.
- **Bounded capture & SSE buffers (`proxy/config.py`, `proxy/app.py`, `models/parsers.py`):** Added `ProxyConfig.max_capture_bytes` (default `4 MiB`) switching oversized requests, responses, and decompression bursts to streaming passthrough without buffering to SQLite; capped `SSETelemetryAccumulator._buffer` at `1 MiB` with line-boundary recovery.
- **Duplicate HTTP header preservation (`proxy/app.py`):** Converted `_filter_headers` to return `list[tuple[str, str]]` via `.multi_items()` and applied response headers using `response.headers.append(k, v)` so multiple `Set-Cookie` and `Vary` headers survive end-to-end.
- **Decoupled healer & precise volatile stabilization (`proxy/healer.py`, `proxy/app.py`):** Added `heal_tools: bool = True` to `heal_request_body` and passed `heal_tools=config.heal` from the proxy so `--pin-cache-key` and `--heal-volatile-system` alone never mutate `tools[]`. Restricted volatile system stabilization to labeled value replacements, preserving static dates and step numbers inside single-paragraph prompts.
- **Read-only `kvseam watch`, `record_turn` error propagation & throttled `--live` (`store/sqlite_store.py`, `proxy/app.py`, `report/live.py`, `cli/main.py`):** Added `read_turns_readonly` (`mode=ro`, `PRAGMA busy_timeout=5000`, `immutable=1` fallback only on read-only filesystem errors) with clean error handling on corrupt DBs. Propagated `record_turn` failures into `on_turn_captured`. Throttled live dashboard rendering and decoupled `simulate_what_if` from the per-turn hot path while reflecting `heal_volatile_system` and `pin_cache_key` in the initial panel.

### Behavior Notes
- `docs/demo/index.html` was regenerated for `v1.1.0` (`uv run kvseam demo -o docs/demo/index.html --json`): `Theoretical Prefix Overlap` is now `21.4%` (`1120/5245`), `Backend Cache Hit Rate` is `12.6%` (`1264/10050`), and `est_actual_cost_usd` is `$0.033034` (reflecting honest eviction exclusion and backend write-cost accounting).
- `docs/PAYLOAD_CONTRACTS.md` clarifies that `tools[]` preserves wire JSON key order (`wire_json`, `sort_keys=False`) while structured blocks inside `messages[].content` are canonicalized with `sort_keys=True`.
- `kvseam gate` in the README GitHub Actions example now explicitly marks `tests/traces/session.jsonl` as a placeholder and documents `--min-backend-hit-rate`.

## [1.0.0] - 2026-12-27

- Initial production release completing milestones Hito 1–12 (`proxy`, `wrap`, `doctor`, `watch`, `analyze`, `diff`, `simulate`, `gate`, `report`, `demo`, `audit-claude`, `--heal`, and `--redact`).
