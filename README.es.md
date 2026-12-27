# Toknix

**El depurador local-first de KV-Cache y Tool-Schema Drift para agentes de IA — 0 Docker, 1 archivo SQLite.**

[🇺🇸 English](README.md) | 🇪🇸 Español | 📖 [Guía de instalación](docs/INSTALL.md#espanol) | 🌐 [Demo interactiva](https://razzxxx.github.io/toknix/)

[![CI](https://github.com/RazzxXx/toknix/actions/workflows/ci.yml/badge.svg)](https://github.com/RazzxXx/toknix/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.12%2B-blue)
![license](https://img.shields.io/badge/license-MIT-green)

**¿Qué hace explicado fácil?** Cuando hablas con una IA o usas un agente de código, normalmente la IA recuerda lo que ya leyó para responder rápido y barato — como leer un libro con un separador de páginas. Pero un cambio mínimo al principio (como poner la hora actual, desordenar la lista de herramientas o colar una petición auxiliar) hace que tire el separador y tenga que releer todo desde la página 1. **Toknix** es una lupa local que se sienta entre tu agente y la IA para enseñarte exactamente qué tiró el separador, cuánto te costó en tiempo o dinero y cómo arreglarlo.

Compatible con **4 ecosistemas**: **OpenAI** (Chat Completions, Responses y llaves 2026 `prompt_cache_*`), **Anthropic Messages** (orden `tools -> system -> messages`, breakpoints `cache_control` y TTL `5m`/`1h`), **Google Gemini** (`:generateContent` / `:streamGenerateContent` con redacción de `?key=`) y **runtimes locales** (**Ollama**, **llama.cpp** `cache_prompt`/`id_slot`, **vLLM**).

**[Abrir la demo interactiva de 8 turnos KV-Block X-Ray](https://razzxxx.github.io/toknix/)** *(traza sintética en HTML autocontenido, 0 recursos externos — también disponible en [`docs/demo/index.html`](docs/demo/index.html))*

<details><summary>📦 Instalación rápida (¿Primera vez en este repositorio?)</summary>

1. **Probar al instante sin clonar (1 comando):**

   ```bash
   uvx --from git+https://github.com/RazzxXx/toknix toknix --help
   ```

2. **Instalar de forma permanente:**

   ```bash
   uv tool install git+https://github.com/RazzxXx/toknix
   # o con pip:
   pip install git+https://github.com/RazzxXx/toknix
   ```

3. **Clonar el repositorio completo:**

   ```bash
   git clone https://github.com/RazzxXx/toknix.git
   cd toknix
   uv sync --all-extras
   ```

Consulta la guía paso a paso para macOS, Linux y Windows en [docs/INSTALL.md#espanol](docs/INSTALL.md#espanol).

</details>

## Instalación

Una vez publicado el primer release en PyPI:

```bash
uvx toknix --version
# o
pip install toknix
```

Desde el código fuente:

```bash
git clone https://github.com/RazzxXx/toknix.git
cd toknix
uv sync --frozen --extra dev --extra tokens
```

## Inicio rápido

```bash
# 0. Probar Toknix offline en 5 segundos (sin API key ni GPU)
toknix demo -o toknix-demo-xray.html --open

# 1. Auditar tu historial local de Claude Code en 2 segundos (sin proxy)
toknix audit-claude

# 2. Probar conectividad, telemetría de caché real y caída de TTFT en tu backend
toknix doctor --upstream http://127.0.0.1:11434 --model qwen2.5:3b --provider ollama

# 3. Envolver cualquier agente sin ensuciar tu shell (opcional: --heal, --redact)
toknix wrap --upstream http://127.0.0.1:11434 --db session.sqlite -- <comando-de-tu-agente>

# 4. Ver métricas en vivo desde una segunda terminal sobre SQLite WAL (sin bloquear)
toknix watch session.sqlite

# 5. Simular arreglos offline (What-If + TTL 5m vs 1h) y generar reporte HTML X-Ray
toknix simulate session.sqlite
toknix report session.sqlite -o xray.html
```

O ejecuta el proxy fail-open directamente con dashboard en vivo, cura activa opt-in (incluyendo los quirúrgicos `--heal-volatile-system` / `--pin-cache-key`) y modo privacidad:

```bash
toknix proxy --upstream https://api.anthropic.com --host 127.0.0.1 --port 8787 \
  --db session.sqlite --live --heal --redact
```

## ¿Por qué Toknix?

- **Block-Boundary X-Ray + `json_path` exacto:** Alinea prefijos en bloques KV configurables (`16`, `32`, `64`) respetando el orden real de cada proveedor — incluido **`tools -> system -> messages`** y `cache_control` top-level en Anthropic — y reporta el JSONPath exacto (`$.system[0]`, `$.tools[0].input_schema...`, `$.model`, `$.speed`, `$.cache_salt`).
- **Precisión de causa raíz (sin ruido):** Clasifica `volatile_system_field`, `system_prompt_swap`, `tool_order_drift`, `tool_schema_mutation` (incluido reordenamiento de llaves JSON), `history_prefix_shift`, `interleaved_request_eviction`, `model_switch`, `parallel_cold_race`, `model_unloaded_eviction` (`keep_alive` en Ollama), `runner_options_drift` (`num_ctx`, `cache_prompt`, `id_slot`, `cache_salt`, `prompt_cache_key`, `thinking`, `speed`, `tool_choice`), `cache_ttl_expired` (solo TTLs cloud — blindado en Ollama local), `breakpoint_misconfigured` y `server_eviction_suspected`.
- **Auditor offline de Claude Code (`toknix audit-claude`):** Escanea recursivamente `~/.claude/projects/**/*.jsonl` (incluyendo `subagents/`), deduplica eventos de streaming por `requestId`/`message.id` (nunca `uuid`), separa hilo principal vs. subagentes y desglosa los 5 tipos de token de Anthropic (`input`, `output`, `cache_read`, `write_5m` `1.25x`, `write_1h` `2.0x`).
- **Simulador Offline What-If y TTL:** Cuantifica tokens y bloques KV rescatados al ordenar `tools[]`, canonizar llaves de schemas y estabilizar campos volátiles, además del punto de equilibrio **TTL 5m vs 1h** con tarifas cloud fechadas (`--input-price` sobreescribible; runtimes locales se mantienen en `$0 API cost`).
- **Cura Activa Segura (`--heal`):** Modo proxy fail-open opt-in que ordena `tools[]` y canoniza llaves de schemas preservando `strict: true`, `mcp_toolset`, `defer_loading`, `input_examples` y **breakpoints `cache_control` finales de Anthropic**. Los modos quirúrgicos `--heal-volatile-system` y `--pin-cache-key` están apagados por defecto.
- **Modo Privacidad (`--redact`) y Dashboard WAL en vivo:** `--redact` elimina texto plano antes de escribir en SQLite/JSONL (y hashea `prompt_cache_key`, `cached_content`, `cache_salt`, `previous_response_id`), fallando cerrado ante errores de redacción. `toknix proxy --live` y `toknix watch` muestran un dashboard Rich en vivo sin tocar la TUI del agente envuelto.

## Cómo se compara Toknix

| Capacidad | Toknix `v1.0.0` | `kvdiff` | `cachetap` | `claude-code-cache-fix` | `/usage` nativo |
| --- | :---: | :---: | :---: | :---: | :---: |
| Proxy fail-open + replay offline | Sí | Replay | Proxy | Proxy Claude | No |
| 4 ecosistemas (OpenAI/Anthropic/Gemini/Local) | Sí | Parcial | Parcial | Solo Claude | Un cliente |
| `json_path` exacto + `PARALLEL_COLD_RACE` | Sí | No | No | No | No |
| `audit-claude` offline (5 tipos de token) | Sí | No | No | No | Una sesión |
| Simulador What-If + TTL 5m/1h + `--redact` | Sí | No | No | No | No |

Lee la comparativa técnica honesta — incluyendo **"When NOT to use Toknix"** — en [`docs/COMPARISON.md`](docs/COMPARISON.md).

## Benchmarks reproducibles

Medido en vivo con **Toknix** en **Apple M1 Pro (16 GB RAM)**, **macOS 26.7.3 (Build 25G342)**, **Python 3.12.10**, **Ollama 0.40.25**, modelo **`qwen2.5:3b`**.

Sonda en vivo `toknix doctor` (`--prefix-tokens 160`):
- Turno 1 (frío): `prompt=1190`, `cached=0`, `load_duration=2837.4 ms`, `prompt_eval=2376.7 ms`, `TTFT=5311.3 ms`
- Turno 2 (caliente): `prompt=1190`, `cached=1183` (**99.4%**), `load_duration=0.8 ms`, `prompt_eval=45.2 ms`, `TTFT=119.4 ms` (**97.8% de caída en TTFT**)

Suite de 5 escenarios (`python benchmarks/run_scenarios.py --mode upstream --upstream http://127.0.0.1:11434 --model qwen2.5:3b --provider ollama --output-dir /tmp/toknix_ollama_bench`):

| Escenario | Reuse de Prefijo (est.) | Cached / Prompt Backend | TTFT p50 | Causa detectada | Rescatado (What-If) |
| --- | ---: | ---: | ---: | --- | ---: |
| `stable_baseline` | 98.6% | 947 / 1443 | 253.9 ms | `none` | 0 tok |
| `volatile_system_timestamp` | 4.6% | 49 / 1452 | 1060.5 ms | `volatile_system_field` (x2) | 614 tok (-> 92.2%) |
| `tool_order_drift` | 62.4% | 1132 / 1428 | 367.7 ms | `tool_order_drift` (x2) | 270 tok (-> 98.1%) |
| `tool_schema_key_mutation` | 80.5% | 792 / 863 | 287.9 ms | `tool_schema_mutation` (x1) | 58 tok (-> 96.6%) |
| `history_compaction_shift` | 49.9% | 591 / 857 | 465.7 ms | `history_prefix_shift` (x1) | 0 tok |

*Nota de honestidad:* La demo interactiva alojada en [`razzxxx.github.io/toknix`](https://razzxxx.github.io/toknix/) usa una **traza sintética de 8 turnos** (generada por `toknix demo`) para ilustrar causas típicas de APIs en la nube (`interleaved_request_eviction`, `parallel_cold_race`, `cache_ttl_expired`, cálculo `5m vs 1h TTL`) sin exponer prompts reales. En `tool_schema_key_mutation`, el `json.Marshal` de Go en Ollama 0.40.25 ordena internamente las llaves de mapas antes de renderizar el prompt, por lo que el turno 2 siguió pegando en caché (`424/439`); serializadores crudos y servidores MCP no canónicos sí sufren invalidaciones reales. Todas las cifras de `Reuse de Prefijo` y `Rescatado (What-If)` arriba están marcadas como `ESTIMATED_CHAR_HEURISTIC` para `qwen2.5:3b`.

Corre la suite determinista sin GPU en cualquier máquina:

```bash
python benchmarks/run_scenarios.py --mode mock --output-dir /tmp/toknix_demo
```

## Gate de CI fork-safe (GitHub Actions)

Corre con `permissions: contents: read` — seguro en pull requests desde forks mediante `GITHUB_STEP_SUMMARY`:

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
          --fail-on-break
          --ignore-compaction
          --github-summary
```

Códigos de salida deterministas: `0` (pass), `1` (violación de umbral o ruptura de caché), `2` (datos insuficientes, ej. `< 2` turnos comparables).

## Gobernanza, seguridad y arquitectura

- [`docs/COMPARISON.md`](docs/COMPARISON.md) — Comparativa honesta frente a alternativas y cuándo no usar Toknix.
- [`docs/INSTALL.md#espanol`](docs/INSTALL.md#espanol) — Guía de instalación paso a paso para principiantes (ES/EN).
- [`README.md`](README.md) — Versión en inglés.
- [`SECURITY.md`](SECURITY.md) — Modelo de amenazas, redacción de headers/query params, `--redact`, `cache_salt` y aviso sobre slots compartidos.
- [`AGENTS.md`](AGENTS.md) — Reglas base y flujo de trabajo para contribuidores.
- [`ARCHITECTURE.md`](ARCHITECTURE.md) — Grafo acíclico de capas verificado por `tools/check_arch.py`.
- [`ROADMAP.md`](ROADMAP.md) — Hitos 1–12 (`v1.0.0`).
- [`docs/PAYLOAD_CONTRACTS.md`](docs/PAYLOAD_CONTRACTS.md) — Contratos de red y semántica de telemetría de caché por proveedor.
- [`benchmarks/README.md`](benchmarks/README.md) — Protocolo reproducible de benchmarks.

## Licencia

MIT — Copyright (c) 2026 Jesus Razzeth Velazquez Moreno
