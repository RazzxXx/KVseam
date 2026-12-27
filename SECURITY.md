# Security Policy & Threat Model

KVSeam is a local-first debugging proxy designed to inspect LLM HTTP/SSE traffic and store KV-cache telemetry in a local SQLite WAL database. Because LLM requests often contain proprietary code, internal prompts, and API credentials, security and fail-open behavior are core invariants.

## Trust Model & Network Exposure

- **Localhost binding by default:** `kvseam proxy` binds to `127.0.0.1` (and `kvseam wrap` binds to `127.0.0.1:0`, an ephemeral loopback port).
- **Do not expose publicly without authentication:** Avoid binding with `--host 0.0.0.0` on untrusted or shared networks. KVSeam does not ship built-in user authentication or TLS termination; if remote access is required, tunnel over SSH or place it behind an authenticated TLS reverse proxy.
- **Zero outbound telemetry:** KVSeam never phones home or transmits traces to any third party. Traffic is forwarded solely to the `--upstream` URL you configure.
- **Fail-open forwarding:** Analysis, healing (`--heal`), redaction (`--redact`), and SQLite storage errors never break client traffic. If `--heal` fails, raw original bytes are forwarded untouched. If `--redact` fails while enabled, persistence fails closed (no plaintext is written to disk) while the live HTTP/SSE response continues uninterrupted.

## Credential & Secret Handling

Before writing turns, error strings, or endpoints to SQLite or JSONL, KVSeam automatically strips or omits credentials:

- **HTTP headers are never persisted:** `Authorization`, `x-api-key`, `x-goog-api-key`, and all other request headers are forwarded in memory only and excluded from SQLite/JSONL storage.
- **Query-string secret redaction:** Sensitive query parameters (`key`, `api_key`, `apikey`, `token`, `access_token`, `auth`, `secret`) — including Google Gemini `?key=...` — are replaced with `REDACTED` before persisting `endpoint` or error messages.
- **Upstream error sanitization:** Upstream connection errors have sensitive query parameters redacted before being returned or recorded.

## Enterprise Privacy Mode (`--redact`)

When debugging proprietary repositories, sensitive prompts, or regulated environments, pass `--redact` to `kvseam proxy` or `kvseam wrap`:

```bash
kvseam proxy --upstream https://api.anthropic.com --redact --db session.sqlite
kvseam wrap --upstream https://api.openai.com --redact -- your-agent
```

With `--redact` enabled:

- `request_raw_json` is replaced by `{"model": ..., "provider": ..., "redacted": true}`.
- System blocks, messages, tool descriptions, and tool JSON schemas are stripped from disk and replaced with deterministic markers preserving SHA-256 hashes, volatile-pattern categories, approximate lengths, token counts, tool names, `schema_hash` / `raw_schema_hash`, and `cache_breakpoints`.
- Sensitive `runtime_options` (`prompt_cache_key`, `cached_content`), user message `name`, and `tool_call_id` values are hashed with SHA-256.
- Offline diagnostics (`analyze`, `diff`, `simulate`, `gate`, `report`, `watch`) continue working over redacted databases without exposing plaintext.
- If the redactor raises an exception, KVSeam fails closed against plaintext leakage (`normalized_payload=None`, redacted placeholder only, stage/type-only `proxy_error`).

Note that if you also use `--db` on a shared machine, protect the SQLite file and its `-wal` / `-shm` sidecar files with standard filesystem permissions (e.g., `chmod 600 session.sqlite*`).

## Shared-Slot KV-Cache Side-Channel Advisory (`llama.cpp` / Multi-Tenant Servers)

In shared or multi-tenant inference servers (such as `llama.cpp` / `llama-server` with shared KV-cache slots), reusing prefix caches across distinct users or security boundaries can expose timing and cache-hit side-channels (for example via `timings.cache_n` or prompt-evaluation latency differences).

- Do **not** share a single KV-cache slot across untrusted tenants.
- Pin explicit per-tenant or per-session slots (`id_slot`) or disable cross-tenant prefix sharing on shared deployments.

## vLLM `cache_salt` Validation & Sanitization

When running behind **vLLM** with prefix-cache isolation via `cache_salt`:

- Treat `cache_salt` as a security-sensitive namespace identifier — reject untrusted, empty, malformed, or excessively long salt values at your API gateway before forwarding to vLLM.
- Generate salts server-side per tenant/session (never let end users freely supply another tenant's `cache_salt`).
- Under KVSeam `--redact` mode, `cache_salt` (along with `prompt_cache_key`, `cached_content`, and `previous_response_id`) is stored solely as a short SHA-256 digest (`sha256:<16hex>`), never in plaintext.

## Reporting a Vulnerability

If you discover a security vulnerability (such as secret leakage into SQLite/JSONL, bypass of `--redact`, unsafe HTML escaping in `kvseam report`, or proxy header handling issues):

1. **Do not** open a public GitHub issue with exploit details or sensitive traces.
2. Open a private GitHub Security Advisory via the repository's **Security** tab (`https://github.com/RazzxXx/kvseam/security/advisories/new`).
3. Include a minimal reproduction payload (with synthetic secrets), the KVSeam version (`kvseam --version`), and Python/OS versions.

We will acknowledge reports promptly and coordinate a fix before public disclosure.
