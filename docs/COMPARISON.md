# How KVSeam Compares

Different tools in the LLM prompt-caching ecosystem solve different slices of the problem. This page offers an honest, technical comparison so you can pick the right tool — including when **not** to use KVSeam.

## Feature Overview

| Capability | KVSeam (`v1.0.0`) | `kvdiff` | `cachetap` | `claude-code-cache-fix` | `cachebreak` | Native `/usage` |
| --- | :---: | :---: | :---: | :---: | :---: | :---: |
| Offline replay & diff (`SQLite` / `JSONL`) | Yes | Yes | Partial | No | Yes | No |
| Transparent local HTTP/SSE proxy (fail-open) | Yes | No | Yes | Yes (Claude-specific) | No | No |
| 4 ecosystems (OpenAI, Anthropic, Gemini, Ollama/`llama.cpp`/vLLM) | Yes | Mostly cloud/traces | Mostly Anthropic/OpenAI | Claude Code only | Mostly Anthropic | Single client |
| Exact `json_path` + KV block-boundary X-Ray | Yes | Text/JSON diff | Basic metrics | No | Break detection | No |
| `PARALLEL_COLD_RACE` & `MODEL_SWITCH` diagnostics | Yes | No | No | No | No | No |
| Local runtime TTL shield (no false 5m TTL on Ollama) | Yes | N/A | N/A | N/A | N/A | N/A |
| Offline Claude Code JSONL auditor (`audit-claude`) | Yes (5 token types) | No | No | No | Partial | Single session |
| Offline What-If + 5m vs 1h TTL simulator | Yes | No | No | No | No | No |
| Opt-in `--heal` (preserves Anthropic breakpoints) | Yes | No | No | Yes (Claude patches) | No | No |
| Plaintext-free `--redact` mode (fail-closed) | Yes | No | No | No | No | N/A |
| Self-contained HTML X-Ray (0 CDNs) + Fork-safe CI gate | Yes | CLI | CLI / TUI | Proxy | CLI | Terminal text |

## Respectful Notes on Alternatives

- **`kvdiff`:** Lightweight choice when you only want a quick CLI diff between two saved request payloads without running a proxy, SQLite store, or HTML report.
- **`cachetap`:** Useful when you want a focused proxy meter for cloud cache hit rates without offline What-If simulation, Claude Code transcript auditing, or local Ollama/`llama.cpp` diagnostics.
- **`claude-code-cache-fix`:** Purpose-built for patching Claude Code-specific caching quirks inside its own proxy path, including specialized TLS/OAuth handling for that binary.
- **`cachebreak`:** Handy minimal detector if you only want a lightweight check for cache break events in traces.
- **Native `/usage` (inside Claude Code or provider consoles):** Zero setup and always accurate for quick session-level totals.

## When NOT to use KVSeam

- **When `/usage` is enough:** If you only want to glance at how many tokens a single session spent and do not need block-level root causes, diffing, or CI enforcement, native `/usage` is simpler.
- **When you need Claude Code binary-specific TLS/OAuth mitigation:** KVSeam is a transparent, provider-agnostic HTTP/SSE debugging proxy and read-only JSONL auditor (`kvseam audit-claude`). It deliberately does not patch vendor binaries or bypass client TLS/OAuth pinning.
- **When you need a hosted multi-tenant SaaS observability platform:** KVSeam is local-first (`127.0.0.1`, one SQLite WAL file, zero outbound telemetry). If you need distributed team dashboards, OpenTelemetry collectors, or long-term cloud retention, pair it with an APM/OTel stack.
- **When you want silent prompt rewriting by default:** KVSeam defaults to strict passthrough (`--heal` and `--heal-volatile-system` are strictly opt-in).

See [`README.md`](../README.md) for quickstart commands and [`SECURITY.md`](../SECURITY.md) for the threat model.
