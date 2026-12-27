# Toknix

![status](https://img.shields.io/badge/status-v0.2--dev-blue)
![python](https://img.shields.io/badge/python-3.12%2B-blue)
![license](https://img.shields.io/badge/license-MIT-green)

Depurador **local-first**, multiplataforma (Linux/macOS) y **cero-Docker** de **KV-Cache / Prefix Caching** y **Tool-Schema Drift** para agentes de IA y modelos locales (`Ollama`, `llama.cpp`, `vLLM`) + APIs compatibles (OpenAI Chat Completions, OpenAI Responses, Anthropic Messages).

## Instalación (desarrollo)

```bash
uv sync --frozen --extra dev --extra tokens
```

## Quickstart

```bash
# 1. Verifica conectividad y telemetría de caché real en tu backend
toknix doctor --upstream http://127.0.0.1:11434 --model llama3.1:8b

# 2. Captura tráfico sin tocar tu shell (puerto efímero local)
toknix wrap --upstream http://127.0.0.1:11434 --db session.sqlite -- <tu-agente>

#    ...o levanta el proxy directamente en modo transparente fail-open
toknix proxy --upstream http://127.0.0.1:11434 --host 127.0.0.1 --port 8787 --db session.sqlite

# 3. Diagnóstico forense, diff, simulación What-If y reporte HTML autocontenido
toknix analyze session.sqlite --block-size 16
toknix diff session.sqlite 1 2 --block-size 16
toknix simulate session.sqlite --block-size 16
toknix gate session.sqlite --min-prefix-reuse 0.85 --max-tool-drift 0
toknix report session.sqlite -o xray.html
```

## Benchmarks reproducibles

```bash
python benchmarks/run_scenarios.py --mode mock --output-dir /tmp/toknix_demo
```

Ver [`benchmarks/README.md`](benchmarks/README.md) para correr los mismos 5 escenarios contra Ollama, `llama-server` o `vLLM` reales.

## Verificación local

```bash
./tools/gate.sh
```

## Gobernanza y Arquitectura

- [`AGENTS.md`](AGENTS.md) — Reglas y secuencia de arranque para desarrollo asistido.
- [`ARCHITECTURE.md`](ARCHITECTURE.md) — Grafo de capas acíclico verificado por `tools/check_arch.py`.
- [`ROADMAP.md`](ROADMAP.md) — Hitos y Definition of Done del MVP.
- [`docs/PAYLOAD_CONTRACTS.md`](docs/PAYLOAD_CONTRACTS.md) — Contratos de payloads/SSE.
- [`benchmarks/README.md`](benchmarks/README.md) — Reglas de reproducibilidad de benchmarks.

## Licencia

MIT — Copyright (c) 2026 Jesus Razzeth Velazquez Moreno
