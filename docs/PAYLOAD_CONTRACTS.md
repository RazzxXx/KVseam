# Payload Contracts

Contratos exactos de request, response y streaming SSE/NDJSON soportados por `kvseam`.

## Formato Canónico de Prefijo (`raw_prefix_bytes`)

`parse_request_payload()` construye `raw_prefix_bytes` en orden estricto de prefijo KV-cache (UTF-8, líneas terminadas en `\n`, JSON compacto con `separators=(",", ":"), ensure_ascii=False`):

```text
SYS:{"cache_control":<str|null>,"text":<str>}
TOOL:{"name":<str>,"description":<str>,"parameters":<wire-order-json-str>}
MSG:{"content":<str>,"name":<str|null>,"role":<str>,"tool_call_id":<str|null>}
```

Nota de fidelidad de wire en `TOOL:`: se serializa con `sort_keys=False` (`wire_json`) para que el reordenamiento de llaves dentro de un JSON Schema MCP se refleje como divergencia real en `raw_prefix_bytes` y `prefix_hash`. En cambio, los bloques estructurados dentro de `messages[].content` se canonizan con `sort_keys=True` para evitar falsos positivos por orden de claves en contenido no-schema. Además, cada `ToolSpec` (alias `ToolSnapshot`) conserva tanto `schema_hash` (hash normalizado con `sort_keys=True`) como `raw_schema_hash` (hash sensible al orden de llaves en el wire).

Orden real por proveedor:
- **Anthropic Messages (`/v1/messages`):** `TOOL: -> SYS: -> MSG:` (física real de prompt caching de Anthropic).
- **OpenAI Chat / Responses / Ollama:** `SYS: -> TOOL: -> MSG:`.

Opciones de ejecución monitoreadas en `runtime_options` (`RUNNER_OPTIONS_DRIFT`):
- **Ollama / `llama.cpp` / vLLM:** `options.num_ctx`, `options.num_gpu`, `keep_alive`, `cache_prompt`, `id_slot`, `cache_salt` (hasheado en modo `--redact`).
- **Anthropic:** `tool_choice`, `thinking`, `effort`, `output_config.effort`, `speed` (`"fast"` / `"standard"`).
- **OpenAI (2026):** `tool_choice`, `response_format_hash` (SHA-256 canónico), `prompt_cache_key`, `prompt_cache_retention` (`in_memory`/`24h`), `prompt_cache_options`, `previous_response_id` (Responses API, hasheado en modo `--redact`).
- **Google Gemini:** `cached_content`, `tool_config`.

Causas forenses v1.0 con prefijo exacto (mutuamente excluyentes con `server_eviction_suspected`):
- `model_switch` (`json_path="$.model"`): cambio de modelo con prefijo idéntico o compatible y caída de caché.
- `parallel_cold_race`: petición concurrente enviada antes de que el turno padre emitiera su primer token (`0 <= delta < parent.ttft_ms / 1000.0`).

Invariante de prefijo: si el turno N+1 mantiene intactos `system_blocks`, `tools` (en el mismo orden) y los mensajes previos, y únicamente agrega mensajes al final, `turn_n1.raw_prefix_bytes.startswith(turn_n.raw_prefix_bytes)` es `True` byte-a-byte.

`prefix_hash` es el SHA-256 hex en minúsculas de `raw_prefix_bytes`.

## Provenance de Tokens (`TokenCountMode`)

- `backend_reported`: cifra entregada directamente por el proveedor o motor de inferencia (`usage`, `timings`, `prompt_eval_count`).
- `exact_tiktoken`: conteo exacto usando `tiktoken.encoding_for_model(model)` **únicamente** para familias OpenAI conocidas (`gpt-*`, `chatgpt-4o*`, `text-embedding-*`, `o1`/`o3`/`o4`, `davinci`/`curie`/`babbage`/`ada`).
- `estimated_char_heuristic`: estimación conservadora `max(1, (len(text) + 3) // 4)` (0 si `text == ""`). Se usa siempre para modelos no-OpenAI (Claude, Llama, Qwen, Mistral, DeepSeek, desconocidos) o si `tiktoken` / su vocabulario no está disponible.

---

## OpenAI Chat Completions (`/v1/chat/completions`)

- **Detección:** path termina en `/chat/completions` (ignorando query string y `/` final).
- **Request payload:**
  - `system_blocks`: mensajes iniciales consecutivos con `role` en `{"system", "developer"}`. Mensajes `system`/`developer` posteriores se preservan dentro de `messages` para no alterar el orden real del prefijo.
  - `tools`: arreglo `tools` (`{"type": "function", "function": {"name", "description", "parameters"}}` o forma plana) y campo legacy `functions`, preservando el índice original.
  - `messages`: mensajes restantes con `role`, `content` (texto directo o JSON canónico para listas de bloques; si contiene `tool_calls`, `function_call` o `images`, se envuelve de forma canónica), `name` y `tool_call_id`.
- **Response / SSE chunks:**
  - TTFT útil en SSE: primer chunk con `choices[].delta.content`, `choices[].delta.tool_calls`, `choices[].delta.reasoning_content` o `choices[].delta.reasoning` no vacíos.
  - Se ignoran líneas vacías, comentarios `:` y `data: [DONE]`.
- **Campos de caché / uso de tokens (`token_count_mode = backend_reported`):**
  - `usage.prompt_tokens` -> `prompt_tokens`
  - `usage.prompt_tokens_details.cached_tokens` -> `cached_tokens` (OpenAI Chat / vLLM)
  - `usage.input_tokens_details.cached_tokens` -> `cached_tokens` (fallback Responses)
  - `usage.prompt_cache_hit_tokens` -> `cached_tokens` (DeepSeek)
  - `usage.completion_tokens` -> `completion_tokens`
  - Compatibilidad `llama.cpp` (`timings`):
    - `timings.cache_n` -> `cached_tokens` (si `usage` no reportó caché)
    - `timings.prompt_n` **excluye** `timings.cache_n`: si `usage.prompt_tokens` no está presente, se calcula `prompt_tokens = timings.prompt_n + timings.cache_n`
    - `timings.predicted_n` -> `completion_tokens` (si `usage.completion_tokens` no está presente)

---

## OpenAI Responses API (`/v1/responses`)

- **Detección:** path termina en `/responses`.
- **Request payload:**
  - `system_blocks`: campo top-level `instructions` (string) más items iniciales consecutivos de `input` con `role` en `{"system", "developer"}`.
  - `tools`: herramientas `function` (planas o anidadas) y built-in (el `name` cae a `type`).
  - `messages`: `input` como string único (`role="user"`) o lista de items (`message`, `function_call`, `function_call_output`, strings).
- **Response / SSE events:**
  - TTFT útil en SSE: eventos `response.output_text.delta`, `response.function_call_arguments.delta` o `response.reasoning_summary_text.delta`.
  - Telemetría leída de `response.usage` en `response.completed` o `usage` en respuesta JSON.
- **Campos de caché / uso de tokens (`token_count_mode = backend_reported`):**
  - `usage.input_tokens` -> `prompt_tokens`
  - `usage.input_tokens_details.cached_tokens` -> `cached_tokens` (también acepta `usage.prompt_tokens_details.cached_tokens` y `usage.prompt_cache_hit_tokens`)
  - `usage.output_tokens` -> `completion_tokens`

---

## Anthropic Messages (`/v1/messages`)

- **Detección:** path termina en `/messages`.
- **Request payload:**
  - `system_blocks`: `system` como string o lista de bloques (preservando `cache_control.type`, por ejemplo `"ephemeral"`).
  - `has_cache_control`: `true` si existe `cache_control` en la raíz del payload (*automatic caching*), en `system`, en `tools` o en bloques de `messages`.
  - `cache_breakpoints`: lista ordenada de `{location, cache_type, ttl}` (`top_level`, `tools[i]`, `system[i]`, `messages[i]`, `messages[i].content[j]`; `ttl` default `"5m"` o `"1h"`). Límite duro de Anthropic: `4` breakpoints.
  - `uncached_trailing_tool_results`: número de bloques `tool_result` posteriores al último breakpoint cuando no existe `cache_control` en la raíz.
  - `tools`: arreglo `tools` con `name`, `description` e `input_schema` canonicalizado en `parameters_canonical_json`.
  - Orden en `raw_prefix_bytes`: **`tools -> system -> messages`**.
  - `messages`: arreglo `messages` con `role` y `content` (string o lista ordenada de bloques `text`, `tool_use`, `tool_result`, etc.).
- **Response / SSE events:**
  - TTFT útil en SSE: evento `content_block_delta` con `delta.text`, `delta.partial_json` o `delta.thinking` no vacíos.
  - Acumulación dividida entre `message_start` (`message.usage`) y `message_delta` (`usage`).
- **Campos de caché / uso de tokens (`token_count_mode = backend_reported`):**
  - `cache_read_input_tokens` -> `cached_tokens` (permanece `null` si el backend no lo reporta)
  - `cache_creation_input_tokens` -> `cache_creation_tokens` (fallback: suma de `ephemeral_5m_input_tokens` + `ephemeral_1h_input_tokens`)
  - `usage.cache_creation.ephemeral_5m_input_tokens` -> `cache_creation_5m_tokens` (`1.25x` write multiplier)
  - `usage.cache_creation.ephemeral_1h_input_tokens` -> `cache_creation_1h_tokens` (`2.0x` write multiplier)
  - `output_tokens` -> `completion_tokens`
  - Fórmula total de prompt: `prompt_tokens = (input_tokens or 0) + (cache_read_input_tokens or 0) + (cache_creation_input_tokens or 0)` cuando al menos uno de esos tres campos está presente.

---

## Ollama Chat (`/api/chat`)

- **Detección:** path termina en `/api/chat`.
- **Request payload:**
  - `system_blocks`: campo opcional `system` y mensajes iniciales consecutivos con `role == "system"`.
  - `tools`: definiciones tipo OpenAI (`{"type": "function", "function": {...}}`) o planas.
  - `messages`: mensajes restantes preservando `content`, `tool_calls`, `images` y `tool_name` / `name`.
- **Response / NDJSON streaming:**
  - Streaming línea a línea JSON (sin prefijo `data:`).
  - TTFT útil: primer objeto con `message.content`, `message.tool_calls` o `response` no vacíos.
- **Campos de caché / uso de tokens (`token_count_mode = backend_reported`):**
  - `prompt_eval_count` -> `prompt_tokens` (ya incluye el total del prompt)
  - `prompt_eval_cached_count` -> `cached_tokens` (fallback a `timings.cache_n` solo si no está presente; si ninguno se reporta, permanece `null` y nunca se inventa `0`)
  - `eval_count` -> `completion_tokens`
  - `load_duration` (ns) -> `load_duration_ms = load_duration / 1e6` (para detectar descargas del modelo por `keep_alive`)
  - `prompt_eval_duration` (ns) -> `prompt_eval_duration_ms = prompt_eval_duration / 1e6`

---

## Google Gemini (`*:generateContent` / `*:streamGenerateContent`)

- **Detección:** path termina en `:generateContent` o `:streamGenerateContent` (ignorando query string), o fallback por clave `contents` sin `messages`.
- **Modelo:** extraído de `/models/<model>:(stream)?generateContent` si no viene en el cuerpo JSON.
- **Request payload:**
  - `system_blocks`: `systemInstruction` / `system_instruction` (`parts[].text` o string).
  - `tools`: `tools[].functionDeclarations` / `function_declarations` y built-ins (preservando `raw_schema_hash` con `sort_keys=False`).
  - `messages`: `contents[]` (`role` + `parts[]`, incluyendo `text`, `functionCall` y `functionResponse`).
  - `runtime_options`: `cachedContent` / `cached_content` y `toolConfig` / `tool_config`.
- **Response / SSE chunks:**
  - TTFT útil en SSE: primer chunk con `candidates[].content.parts[]` conteniendo `text` o `functionCall` no vacíos.
- **Campos de caché / uso de tokens (`token_count_mode = backend_reported`):**
  - `usageMetadata.promptTokenCount` -> `prompt_tokens`
  - `usageMetadata.cachedContentTokenCount` -> `cached_tokens` (permanece `null` si no viene reportado)
  - `usageMetadata.candidatesTokenCount` (+ `thoughtsTokenCount` si aplica) -> `completion_tokens`
- **Seguridad de proxy:** `?key=`, `?api_key=`, `?token=` y el header `x-goog-api-key` se reenvían únicamente en vuelo y se redactan como `REDACTED` antes de persistir en SQLite o JSONL.
