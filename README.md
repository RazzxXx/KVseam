# Toknix

![status](https://img.shields.io/badge/status-arena%20ready-blue)
![python](https://img.shields.io/badge/python-3.12%2B-blue)
![license](https://img.shields.io/badge/license-MIT-green)

Depurador **local-first**, multiplataforma (Linux/macOS) y **cero-Docker** de **KV-Cache / Prefix Caching** y **Tool-Schema Drift** para agentes de IA y modelos locales (`llama.cpp`, Ollama, LM Studio, vLLM) + APIs compatibles (OpenAI / Anthropic).

> **Estado actual:** Arena de trabajo inicializada (`0.1.0-dev`). La lógica del MVP se implementará según [`ROADMAP.md`](ROADMAP.md).

## Instalación (desarrollo)

```bash
uv sync --all-extras
```

## Verificación local

```bash
./tools/gate.sh
```

## Quickstart *(placeholder)*

```bash
toknix --version
toknix --help
```

## Gobernanza y Arquitectura

- [`AGENTS.md`](AGENTS.md) — Reglas y secuencia de arranque para desarrollo asistido.
- [`ARCHITECTURE.md`](ARCHITECTURE.md) — Grafo de capas acíclico verificado por `tools/check_arch.py`.
- [`ROADMAP.md`](ROADMAP.md) — Hitos y Definition of Done del MVP.
- [`docs/PAYLOAD_CONTRACTS.md`](docs/PAYLOAD_CONTRACTS.md) — Contratos de payloads/SSE.
- [`benchmarks/README.md`](benchmarks/README.md) — Reglas de reproducibilidad de benchmarks.

## Licencia

MIT — Copyright (c) 2026 Jesus Razzeth Velazquez Moreno
