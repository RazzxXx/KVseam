# Benchmarks

## Regla de oro

Solo se aceptan benchmarks **reproducibles** que registren:

- Hardware exacto (chip/CPU, RAM, OS y versión).
- Versiones exactas de Python, `kvseam` y runtime evaluado (`ollama`, `llama-server`, vLLM, etc.).
- Comando exacto y seed / fixtures usados para reproducir la corrida.
- Distinción explícita entre métricas **exactas** (tokenizer conocido) y **estimadas**.

Nunca se publican cifras inventadas, extrapoladas ni no reproducibles.

## Escenarios incluidos en `benchmarks/run_scenarios.py`

1. `stable_baseline`: prefijo estable append-only.
2. `volatile_system_timestamp`: timestamp ISO-8601 mutando dentro de `system_blocks`.
3. `tool_order_drift`: mismo conjunto de tools con orden alterado.
4. `tool_schema_key_mutation`: mismas propiedades semánticas con orden de llaves JSON invertido.
5. `history_compaction_shift`: resumen/compactación que desplaza los mensajes iniciales.

## Reproducción sin GPU (mock determinista)

```bash
uv run python benchmarks/run_scenarios.py --mode mock --output-dir /tmp/kvseam_demo
```

Genera `scenarios.sqlite`, `results.json` (con metadatos de entorno, comando exacto y provenance) y `xray.html`.

## Reproducción contra runtime local real (Ollama / `llama-server` / vLLM)

```bash
uv run python benchmarks/run_scenarios.py \
  --mode upstream \
  --upstream http://127.0.0.1:11434 \
  --model llama3.1:8b \
  --provider ollama \
  --output-dir /tmp/kvseam_ollama_bench
```

Para `llama-server` o `vLLM` (API compatible OpenAI):

```bash
uv run python benchmarks/run_scenarios.py \
  --mode upstream \
  --upstream http://127.0.0.1:8080 \
  --model <tu-modelo> \
  --provider openai \
  --output-dir /tmp/kvseam_vllm_bench
```
