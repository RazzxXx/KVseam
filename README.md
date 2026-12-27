# Toknix

**The local-first KV-Cache & Tool-Schema Drift debugger for LLM agents — 0 Docker, 1 SQLite file.**

[![CI](https://github.com/RazzxXx/toknix/actions/workflows/ci.yml/badge.svg)](https://github.com/RazzxXx/toknix/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.12%2B-blue)
![license](https://img.shields.io/badge/license-MIT-green)

Toknix sits transparently between your AI agent and **Ollama**, **llama.cpp**, **vLLM**, **OpenAI** (Chat Completions & Responses), or **Anthropic Messages**, pinpointing the exact byte, token, KV block, and schema field that broke your prefix cache — and proving how much prefill compute you rescue before spending a single API call.

**[Open the interactive KV-Block X-Ray demo](docs/demo/index.html)** *(self-contained HTML, 0 external assets)*

## Quickstart (3 commands)

```bash
# 1. Probe live backend connectivity, cache telemetry, and TTFT drop
toknix doctor --upstream http://127.0.0.1:11434 --model qwen2.5:3b --provider ollama

# 2. Capture any agent without touching your shell (add --heal for safe opt-in normalization)
toknix wrap --upstream http://127.0.0.1:11434 --db session.sqlite -- <your-agent-command>

# 3. Open the self-contained interactive X-Ray report
toknix report session.sqlite -o xray.html
```

Or run the transparent fail-open proxy directly:

```bash
toknix proxy --upstream http://127.0.0.1:11434 --host 127.0.0.1 --port 8787 --db session.sqlite --heal
```

## Why Toknix?

- **Block-Boundary X-Ray:** Aligns prefixes at configurable KV block sizes (`16`, `32`, `64`) respecting each provider's real wire physics — including Anthropic's **`tools -> system -> messages`** ordering and top-level `cache_control`.
- **Root-Cause Precision (not noise):** Distinguishes `volatile_system_field`, `system_prompt_swap`, `tool_order_drift`, `tool_schema_mutation` (including semantically identical JSON key reordering), `history_prefix_shift`, `interleaved_request_eviction` (title generators evicting your main cache), `model_unloaded_eviction` (Ollama `keep_alive`), `runner_options_drift` (`num_ctx`, `thinking`, `tool_choice`, `response_format`), and `server_eviction_suspected` with strict anti-false-positive filters.
- **Offline What-If Simulator:** Quantifies rescued tokens and KV blocks from sorting `tools[]`, canonicalizing schema keys, and stabilizing volatile fields — 100% offline.
- **Opt-In Safe `--heal`:** Fail-open proxy mode that deterministically sorts `tools[]` and canonicalizes schema keys while preserving `strict: true`, `mcp_toolset`, `defer_loading`, `input_examples`, and **Anthropic trailing `cache_control` breakpoints** (skipping unsafe sorts on multiple or mid-array breakpoints).
- **Metric Honesty:** Explicitly separates `backend_reported`, `exact_tiktoken` (OpenAI families only), and `estimated_char_heuristic` (`~4 chars/token`). Never invents `0` when a backend omits cache telemetry.

## Reproducible Benchmarks

Measured live with **Toknix** on **Apple M1 Pro (16 GB RAM)**, **macOS 26.7.3 (Build 25G342)**, **Python 3.12.10**, **Ollama 0.40.25**, model **`qwen2.5:3b`**.

Live `toknix doctor` probe (`--prefix-tokens 160`):
- Turn 1 (cold): `prompt=1190`, `cached=0`, `load_duration=2837.4 ms`, `prompt_eval=2376.7 ms`, `TTFT=5311.3 ms`
- Turn 2 (warm): `prompt=1190`, `cached=1183` (**99.4%**), `load_duration=0.8 ms`, `prompt_eval=45.2 ms`, `TTFT=119.4 ms` (**97.8% TTFT drop**)

5-scenario suite (`python benchmarks/run_scenarios.py --mode upstream --upstream http://127.0.0.1:11434 --model qwen2.5:3b --provider ollama --output-dir /tmp/toknix_ollama_bench`):

| Scenario | Prefix Reuse (est.) | Backend Cached / Prompt | TTFT p50 | Detected Cause | What-If Rescued |
| --- | ---: | ---: | ---: | --- | ---: |
| `stable_baseline` | 98.6% | 947 / 1443 | 253.9 ms | `none` | 0 tok |
| `volatile_system_timestamp` | 4.6% | 49 / 1452 | 1060.5 ms | `volatile_system_field` (x2) | 614 tok (-> 92.2%) |
| `tool_order_drift` | 62.4% | 1132 / 1428 | 367.7 ms | `tool_order_drift` (x2) | 270 tok (-> 98.1%) |
| `tool_schema_key_mutation` | 80.5% | 792 / 863 | 287.9 ms | `tool_schema_mutation` (x1) | 58 tok (-> 96.6%) |
| `history_compaction_shift` | 49.9% | 591 / 857 | 465.7 ms | `history_prefix_shift` (x1) | 0 tok |

*Honesty note:* On `tool_schema_key_mutation`, Ollama 0.40.25's Go `json.Marshal` internally sorts map keys before prompt rendering so turn 2 still hit backend cache (`424/439`); raw-JSON serializers and non-canonical MCP servers suffer real invalidations. All block-boundary `Prefix Reuse` and `What-If Rescued` figures above are marked `ESTIMATED_CHAR_HEURISTIC` for `qwen2.5:3b`.

Run the deterministic 0-GPU reproduction suite anywhere:

```bash
python benchmarks/run_scenarios.py --mode mock --output-dir /tmp/toknix_demo
```

## Fork-Safe CI Gate (GitHub Actions)

Runs with `permissions: contents: read` — works safely on pull requests from forks via `GITHUB_STEP_SUMMARY`:

```yaml
name: KV-Cache Gate
on: [pull_request]

permissions:
  contents: read

jobs:
  toknix-gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
      - run: uv sync --frozen --extra dev --extra tokens
      - run: >
          uv run toknix gate tests/traces/session.jsonl
          --min-prefix-reuse 0.85
          --max-tool-drift 0
          --github-summary
```

## Installation (development)

```bash
uv sync --frozen --extra dev --extra tokens
./tools/gate.sh
```

## Governance & Architecture

- [`AGENTS.md`](AGENTS.md) — Core invariants and contributor workflow.
- [`ARCHITECTURE.md`](ARCHITECTURE.md) — Strict acyclic layer graph enforced by `tools/check_arch.py`.
- [`ROADMAP.md`](ROADMAP.md) — Milestones Hito 1–6.
- [`docs/PAYLOAD_CONTRACTS.md`](docs/PAYLOAD_CONTRACTS.md) — Provider wire contracts & cache telemetry semantics.
- [`benchmarks/README.md`](benchmarks/README.md) — Reproducible benchmark protocol.

## License

MIT — Copyright (c) 2026 Jesus Razzeth Velazquez Moreno
