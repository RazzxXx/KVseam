# KVSeam

**The local-first KV-Cache & Tool-Schema Drift debugger for LLM agents — 0 Docker, 1 SQLite file.**

🇺🇸 English | 🇪🇸 [Español](README.es.md) | 📖 [Installation Guide / Guía de instalación](docs/INSTALL.md) | 🌐 [Live Demo](https://razzxxx.github.io/kvseam/)

[![CI](https://github.com/RazzxXx/kvseam/actions/workflows/ci.yml/badge.svg)](https://github.com/RazzxXx/kvseam/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.12%2B-blue)
![license](https://img.shields.io/badge/license-MIT-green)

KVSeam sits transparently between your AI agent and **4 major ecosystems** — **OpenAI** (Chat Completions, Responses & 2026 `prompt_cache_*` keys), **Anthropic Messages** (`tools -> system -> messages` order, `cache_control` breakpoints & `5m`/`1h` TTL), **Google Gemini** (`:generateContent` / `:streamGenerateContent` with `?key=` redaction), and **local runtimes** (**Ollama**, **llama.cpp** `cache_prompt`/`id_slot`, **vLLM**) — pinpointing the exact byte, token, KV block, and schema field that broke your prefix cache.

**[Open the interactive 8-turn KV-Block X-Ray demo](https://razzxxx.github.io/kvseam/)** *(synthetic demo trace in self-contained HTML, 0 external assets — also committed at [`docs/demo/index.html`](docs/demo/index.html))*

<details><summary>👋 New here? What KVSeam does in plain English / ¿Qué hace KVSeam explicado fácil?</summary>

**English:** When you chat with an AI or run a coding agent, the AI usually keeps track of what it already read so follow-up answers stay fast and cheap — like reading a book with a bookmark. However, a tiny change at the start (such as inserting the current timestamp, shuffling the order of tools, or sneaking in a side request) knocks the bookmark out and forces the AI to re-read everything from page 1. KVSeam is a local magnifying glass that sits between your agent and the AI to show you exactly what knocked the bookmark out, how much extra reading it cost, and how to fix it.

**Español:** Cuando hablas con una IA o usas un agente de código, normalmente la IA recuerda lo que ya leyó para responder rápido y barato — como leer un libro con un separador de páginas. Pero un cambio mínimo al principio (como poner la hora actual, desordenar la lista de herramientas o colar una petición auxiliar) hace que tire el separador y tenga que releer todo desde la página 1. KVSeam es una lupa local que se sienta entre tu agente y la IA para enseñarte exactamente qué tiró el separador, cuánto te costó en tiempo o dinero y cómo arreglarlo.

</details>

<details><summary>📦 Installation Guide / Guía de instalación (First time in this repo?)</summary>

1. **Try instantly without cloning / Probar al instante sin clonar (1 command):**

   ```bash
   uvx --from git+https://github.com/RazzxXx/kvseam kvseam --help
   ```

2. **Install permanently / Instalar de forma permanente:**

   ```bash
   uv tool install git+https://github.com/RazzxXx/kvseam
   # or / o con pip:
   pip install git+https://github.com/RazzxXx/kvseam
   ```

3. **Clone the full repo / Clonar el repositorio completo:**

   ```bash
   git clone https://github.com/RazzxXx/kvseam.git
   cd kvseam
   uv sync --all-extras
   ```

Full step-by-step guide (macOS, Linux & Windows): [docs/INSTALL.md](docs/INSTALL.md) (English) | [docs/INSTALL.md#espanol](docs/INSTALL.md#espanol) (Español).

</details>

## Installation

Once the first release is published to PyPI:

```bash
uvx kvseam --version
# or
pip install kvseam
```

From source:

```bash
git clone https://github.com/RazzxXx/kvseam.git
cd kvseam
uv sync --frozen --extra dev --extra tokens
```

## Quickstart

```bash
# 0. Try KVSeam offline in 5 seconds (no API key or GPU required)
kvseam demo -o kvseam-demo-xray.html --open

# 1. Audit your existing local Claude Code transcripts in 2 seconds (no proxy needed)
kvseam audit-claude

# 2. Probe live backend connectivity, cache telemetry, and TTFT drop
kvseam doctor --upstream http://127.0.0.1:11434 --model qwen2.5:3b --provider ollama

# 3. Wrap any agent command without touching your shell (optional: --heal, --redact)
kvseam wrap --upstream http://127.0.0.1:11434 --db session.sqlite -- <your-agent-command>

# 4. Watch live KPIs from a second terminal over SQLite WAL (non-blocking)
kvseam watch session.sqlite

# 5. Run offline What-If + 5m vs 1h TTL simulation and generate an HTML X-Ray report
kvseam simulate session.sqlite
kvseam report session.sqlite -o xray.html
```

Or launch the standalone fail-open proxy with live dashboard, opt-in auto-healing (plus surgical `--heal-volatile-system` / `--pin-cache-key`), and enterprise privacy mode:

```bash
kvseam proxy --upstream https://api.anthropic.com --host 127.0.0.1 --port 8787 \
  --db session.sqlite --live --heal --redact
```

## Why KVSeam?

- **Block-Boundary X-Ray + Exact `json_path`:** Aligns prefixes at configurable KV block sizes (`16`, `32`, `64`) respecting each provider's real wire physics — including Anthropic's **`tools -> system -> messages`** ordering and top-level `cache_control` — and reports exact JSONPaths (`$.system[0]`, `$.tools[0].input_schema...`, `$.model`, `$.speed`, `$.cache_salt`).
- **Root-Cause Precision (not noise):** Classifies `volatile_system_field`, `system_prompt_swap`, `tool_order_drift`, `tool_schema_mutation` (including semantically identical JSON key reordering), `history_prefix_shift`, `interleaved_request_eviction`, `model_switch`, `parallel_cold_race`, `model_unloaded_eviction` (Ollama `keep_alive`), `runner_options_drift` (`num_ctx`, `cache_prompt`, `id_slot`, `cache_salt`, `prompt_cache_key`, `thinking`, `speed`, `tool_choice`), `cache_ttl_expired` (cloud TTLs only — shielded on local Ollama!), `breakpoint_misconfigured`, and `server_eviction_suspected`.
- **Offline Claude Code Auditor (`kvseam audit-claude`):** Recursively scans `~/.claude/projects/**/*.jsonl` (including `subagents/`), deduplicates streaming chunks by `requestId`/`message.id` (never `uuid`), separates main vs. sidechain lanes, and accounts for all 5 Anthropic token types (`input`, `output`, `cache_read`, `write_5m` `1.25x`, `write_1h` `2.0x`).
- **Offline What-If & TTL Simulator:** Quantifies rescued tokens and KV blocks from sorting `tools[]`, canonicalizing schema keys, and stabilizing volatile fields, plus **5m vs 1h TTL** break-even math with dated cloud pricing (`--input-price` override; local runtimes remain `$0 API cost`).
- **Opt-In Safe `--heal`:** Fail-open proxy mode that deterministically sorts `tools[]` and canonicalizes schema keys while preserving `strict: true`, `mcp_toolset`, `defer_loading`, `input_examples`, and **Anthropic trailing `cache_control` breakpoints**. Surgical `--heal-volatile-system` and `--pin-cache-key` remain off by default.
- **Privacy Mode (`--redact`) & Live WAL Dashboard:** `--redact` strips prompt, message, and tool plaintext, redacts all query parameter values (and strips `user:pass@` userinfo from `upstream_url`), and hashes all `runtime_options` except a strict scalar/enum allowlist before writing to SQLite/JSONL — failing closed if redaction errors. SQLite `.sqlite`/`.sqlite-wal`/`.sqlite-shm` files are automatically hardened to `0600` on POSIX. `kvseam proxy --live` and read-only `kvseam watch` render a Rich live dashboard without touching the wrapped agent's TUI.

## How KVSeam Compares

| Capability | KVSeam `v1.1.0` | `kvdiff` | `cachetap` | `claude-code-cache-fix` | Native `/usage` |
| --- | :---: | :---: | :---: | :---: | :---: |
| Fail-open proxy + offline replay | Yes | Replay | Proxy | Claude proxy | No |
| 4 ecosystems (OpenAI/Anthropic/Gemini/Local) | Yes | Partial | Partial | Claude only | Single client |
| Exact `json_path` + `PARALLEL_COLD_RACE` | Yes | No | No | No | No |
| Offline `audit-claude` (5 token types) | Yes | No | No | No | Single session |
| What-If + 5m/1h TTL simulator + `--redact` | Yes | No | No | No | No |

Read the full honest comparison — including **"When NOT to use KVSeam"** — in [`docs/COMPARISON.md`](docs/COMPARISON.md).

## Reproducible Benchmarks

Measured live with **KVSeam** on **Apple M1 Pro (16 GB RAM)**, **macOS 26.7.3 (Build 25G342)**, **Python 3.12.10**, **Ollama 0.40.25**, model **`qwen2.5:3b`**.

Live `kvseam doctor` probe (`--prefix-tokens 160`):
- Turn 1 (cold): `prompt=1190`, `cached=0`, `load_duration=2837.4 ms`, `prompt_eval=2376.7 ms`, `TTFT=5311.3 ms`
- Turn 2 (warm): `prompt=1190`, `cached=1183` (**99.4%**), `load_duration=0.8 ms`, `prompt_eval=45.2 ms`, `TTFT=119.4 ms` (**97.8% TTFT drop**)

5-scenario suite (`uv run python benchmarks/run_scenarios.py --mode upstream --upstream http://127.0.0.1:11434 --model qwen2.5:3b --provider ollama --output-dir /tmp/kvseam_ollama_bench`):

| Scenario | Theoretical Overlap (est.) | Backend Cached / Prompt | TTFT p50 | Detected Cause | What-If Rescued |
| --- | ---: | ---: | ---: | --- | ---: |
| `stable_baseline` | 98.6% | 947 / 1443 | 253.9 ms | `none` | 0 tok |
| `volatile_system_timestamp` | 4.6% | 49 / 1452 | 1060.5 ms | `volatile_system_field` (x2) | 614 tok (-> 92.2%) |
| `tool_order_drift` | 62.4% | 1132 / 1428 | 367.7 ms | `tool_order_drift` (x2) | 270 tok (-> 98.1%) |
| `tool_schema_key_mutation` | 80.5% | 792 / 863 | 287.9 ms | `tool_schema_mutation` (x1) | 58 tok (-> 96.6%) |
| `history_compaction_shift` | 49.9% | 591 / 857 | 465.7 ms | `history_prefix_shift` (x1) | 0 tok |

*Honesty note:* The live demo hosted at [`razzxxx.github.io/kvseam`](https://razzxxx.github.io/kvseam/) uses a **synthetic 8-turn trace** (generated by `kvseam demo -o docs/demo/index.html --json`, `v1.1.0` snapshot: **Theoretical Prefix Overlap** `21.4%` (`1120/5245`) -> simulated `38.6%`, **Backend Cache Hit Rate** `12.6%` (`1264/10050`), `979` wasted prefix tokens / `68` blocks, `4336` evicted tokens, What-If rescued `920` tok / `64` blk, est. actual cost `$0.0330` vs simulated `$0.0306` (`$0.0025` est. savings), `5m -> 1h` TTL est. savings `$0.0023`) to showcase cloud-style causes (`interleaved_request_eviction`, `parallel_cold_race`, `cache_ttl_expired`, `5m vs 1h TTL` cost math) without publishing real prompts. On `tool_schema_key_mutation`, Ollama 0.40.25's Go `json.Marshal` internally sorts map keys before prompt rendering so turn 2 still hit backend cache (`424/439`); raw-JSON serializers and non-canonical MCP servers suffer real invalidations. All block-boundary `Theoretical Overlap` and `What-If Rescued` figures above are marked `ESTIMATED_CHAR_HEURISTIC` for `qwen2.5:3b` (and `tiktoken (canonical prefix)` for known OpenAI models).

Run the deterministic 0-GPU reproduction suite anywhere:

```bash
uv run python benchmarks/run_scenarios.py --mode mock --output-dir /tmp/kvseam_demo
```

## Fork-Safe CI Gate (GitHub Actions)

Runs with `permissions: contents: read` — works safely on pull requests from forks via `GITHUB_STEP_SUMMARY`:

```yaml
name: KV-Cache Gate
on: [pull_request]

permissions:
  contents: read

jobs:
  kvseam-gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
      - run: uv sync --frozen --extra dev --extra tokens
      # Placeholder path: replace tests/traces/session.jsonl with a real captured trace
      - run: >
          uv run kvseam gate tests/traces/session.jsonl
          --min-prefix-reuse 0.85
          --min-backend-hit-rate 0.70
          --max-tool-drift 0
          --fail-on-break
          --ignore-compaction
          --github-summary
```

Use `--min-backend-hit-rate` to gate on backend-reported KV-cache hits (it fails explicitly if the trace lacks backend cache telemetry). Without `--fail-on-break`, `gate` prints a warning whenever backend-evicted tokens are detected. Deterministic exit codes: `0` (pass), `1` (threshold violation or cache break), `2` (insufficient data, e.g., `< 2` comparable turns).

## Governance, Security & Architecture

- [`CHANGELOG.md`](CHANGELOG.md) — Release history (`v1.1.0`).
- [`docs/COMPARISON.md`](docs/COMPARISON.md) — Honest comparison with alternatives & when not to use KVSeam.
- [`docs/INSTALL.md`](docs/INSTALL.md) — First-time installation guide (English & Español).
- [`README.es.md`](README.es.md) — Full README in Spanish.
- [`SECURITY.md`](SECURITY.md) — Threat model, query-string/header redaction, `--redact`, `cache_salt` and shared-slot advisories.
- [`AGENTS.md`](AGENTS.md) — Core invariants and contributor workflow.
- [`ARCHITECTURE.md`](ARCHITECTURE.md) — Strict acyclic layer graph enforced by `tools/check_arch.py`.
- [`ROADMAP.md`](ROADMAP.md) — Milestones Hito 1–12 (`v1.0.0`).
- [`docs/PAYLOAD_CONTRACTS.md`](docs/PAYLOAD_CONTRACTS.md) — Provider wire contracts & cache telemetry semantics.
- [`benchmarks/README.md`](benchmarks/README.md) — Reproducible benchmark protocol.

## License

MIT — Copyright (c) 2026 Jesus Razzeth Velazquez Moreno
