"""Unit tests for domain models, provider parsers, SSE accumulator, and tokenizer."""

from __future__ import annotations

import json
import sys
import types

import pytest

from kvseam.models import (
    BlockAlignment,
    CacheTelemetry,
    CapturedTurn,
    DivergenceReport,
    ProviderFormat,
    RootCauseCode,
    SSETelemetryAccumulator,
    TokenCountMode,
    canonical_json,
    count_tokens,
    detect_provider,
    estimate_tokens_heuristic,
    extract_response_telemetry,
    is_tiktoken_exact_model,
    parse_request_payload,
)
from kvseam.models import tokenizer as tokenizer_mod


def test_parse_openai_chat_request_and_prefix_invariant() -> None:
    req_t1 = {
        "model": "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": "You are precise."},
            {"role": "developer", "content": "Follow JSON rules."},
            {"role": "user", "content": "Hello"},
            {"role": "system", "content": "Mid-chat reminder"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Fetch weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_docs",
                    "description": "Search docs",
                    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
                },
            },
        ],
        "functions": [
            {"name": "legacy_fn", "description": "Old fn", "parameters": {"type": "object"}}
        ],
    }
    raw_t1 = json.dumps(req_t1).encode("utf-8")
    p1 = parse_request_payload(raw_t1, endpoint="/v1/chat/completions?foo=bar")

    assert p1.provider is ProviderFormat.OPENAI_CHAT
    assert p1.model == "gpt-4o-mini"
    assert [b.text for b in p1.system_blocks] == ["You are precise.", "Follow JSON rules."]
    assert [t.name for t in p1.tools] == ["get_weather", "search_docs", "legacy_fn"]
    assert [t.index for t in p1.tools] == [0, 1, 2]
    assert [m.role for m in p1.messages] == ["user", "system"]
    assert p1.parse_warnings == ()

    # Turn 2 appends assistant + tool call + user message -> exact prefix match
    req_t2 = json.loads(raw_t1)
    req_t2["messages"].append(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "get_weather"}}],
        }
    )
    req_t2["messages"].append({"role": "tool", "tool_call_id": "c1", "content": '{"temp":22}'})
    p2 = parse_request_payload(json.dumps(req_t2).encode("utf-8"), endpoint="/v1/chat/completions")
    assert p2.raw_prefix_bytes.startswith(p1.raw_prefix_bytes)
    assert p2.prefix_hash != p1.prefix_hash

    # Swapping tool order breaks prefix equality
    req_swapped = json.loads(raw_t1)
    req_swapped["tools"] = [req_swapped["tools"][1], req_swapped["tools"][0]]
    p_swapped = parse_request_payload(
        json.dumps(req_swapped).encode("utf-8"), endpoint="/v1/chat/completions"
    )
    assert not p_swapped.raw_prefix_bytes.startswith(p1.raw_prefix_bytes)
    assert p_swapped.prefix_hash != p1.prefix_hash


def test_tool_schema_wire_key_order_preserved() -> None:
    req_a = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "mcp_query",
                    "description": "Query",
                    "parameters": {
                        "type": "object",
                        "properties": {"alpha": {"type": "string"}, "beta": {"type": "integer"}},
                    },
                },
            }
        ],
    }
    req_b = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "mcp_query",
                    "description": "Query",
                    "parameters": {
                        "properties": {"beta": {"type": "integer"}, "alpha": {"type": "string"}},
                        "type": "object",
                    },
                },
            }
        ],
    }
    pa = parse_request_payload(json.dumps(req_a).encode("utf-8"), endpoint="/v1/chat/completions")
    pb = parse_request_payload(json.dumps(req_b).encode("utf-8"), endpoint="/v1/chat/completions")

    assert pa.tools[0].schema_hash == pb.tools[0].schema_hash
    assert pa.tools[0].raw_schema_hash != pb.tools[0].raw_schema_hash
    assert pa.raw_prefix_bytes != pb.raw_prefix_bytes
    assert pa.prefix_hash != pb.prefix_hash


def test_extract_ollama_cached_count_durations_and_deepseek() -> None:
    # Native Ollama with prompt_eval_cached_count and nanosecond durations
    ollama_cached_body = json.dumps(
        {
            "prompt_eval_count": 200,
            "prompt_eval_cached_count": 160,
            "eval_count": 12,
            "load_duration": 1_250_000_000,
            "prompt_eval_duration": 42_500_000,
        }
    ).encode("utf-8")
    t_ol = extract_response_telemetry(ollama_cached_body, ProviderFormat.OLLAMA_CHAT)
    assert t_ol is not None
    assert t_ol.prompt_tokens == 200
    assert t_ol.cached_tokens == 160
    assert t_ol.completion_tokens == 12
    assert t_ol.load_duration_ms == pytest.approx(1250.0)
    assert t_ol.prompt_eval_duration_ms == pytest.approx(42.5)
    assert t_ol.cache_hit_ratio == pytest.approx(0.8)

    # Ollama NDJSON stream preserves durations and prompt_eval_cached_count
    acc = SSETelemetryAccumulator(ProviderFormat.OLLAMA_CHAT)
    acc.feed(
        b'{"done":true,"prompt_eval_count":100,"prompt_eval_cached_count":64,'
        b'"eval_count":5,"load_duration":600000000,"prompt_eval_duration":15000000}\n'
    )
    t_ol_sse = acc.finalize()
    assert t_ol_sse is not None
    assert t_ol_sse.cached_tokens == 64
    assert t_ol_sse.load_duration_ms == pytest.approx(600.0)
    assert t_ol_sse.prompt_eval_duration_ms == pytest.approx(15.0)

    # DeepSeek prompt_cache_hit_tokens
    ds_body = json.dumps(
        {
            "usage": {
                "prompt_tokens": 128,
                "completion_tokens": 16,
                "prompt_cache_hit_tokens": 96,
            }
        }
    ).encode("utf-8")
    t_ds = extract_response_telemetry(ds_body, ProviderFormat.OPENAI_CHAT)
    assert t_ds is not None
    assert t_ds.prompt_tokens == 128
    assert t_ds.cached_tokens == 96
    assert t_ds.completion_tokens == 16


def test_parse_openai_responses_request() -> None:
    payload = {
        "model": "gpt-4.1",
        "instructions": "Be concise.",
        "tools": [
            {"type": "web_search_preview"},
            {
                "type": "function",
                "name": "lookup",
                "description": "Lookup ID",
                "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
            },
        ],
        "input": [
            {"role": "developer", "content": "Output markdown."},
            {"role": "user", "content": [{"type": "input_text", "text": "Lookup 42"}]},
            {
                "type": "function_call",
                "call_id": "call_42",
                "name": "lookup",
                "arguments": '{"id":"42"}',
            },
            {"type": "function_call_output", "call_id": "call_42", "output": {"ok": True}},
        ],
    }
    parsed = parse_request_payload(json.dumps(payload).encode("utf-8"), endpoint="/v1/responses")
    assert parsed.provider is ProviderFormat.OPENAI_RESPONSES
    assert [b.text for b in parsed.system_blocks] == ["Be concise.", "Output markdown."]
    assert [t.name for t in parsed.tools] == ["web_search_preview", "lookup"]
    assert [m.role for m in parsed.messages] == ["user", "assistant", "tool"]
    assert parsed.messages[1].tool_call_id == "call_42"
    assert parsed.messages[2].tool_call_id == "call_42"


def test_parse_anthropic_messages_request() -> None:
    payload = {
        "model": "claude-3-5-sonnet-20241022",
        "max_tokens": 1024,
        "system": [
            {
                "type": "text",
                "text": "Static policy.",
                "cache_control": {"type": "ephemeral"},
            },
            {"type": "text", "text": "Dynamic note."},
        ],
        "tools": [
            {
                "name": "read_file",
                "description": "Reads a file",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
            }
        ],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Read a.py"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "tu_1", "name": "read_file", "input": {"p": "a.py"}}
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "print(1)"}],
            },
        ],
    }
    parsed = parse_request_payload(json.dumps(payload).encode("utf-8"), endpoint="/v1/messages")
    assert parsed.provider is ProviderFormat.ANTHROPIC_MESSAGES
    assert len(parsed.system_blocks) == 2
    assert parsed.system_blocks[0].cache_control == "ephemeral"
    assert parsed.system_blocks[1].cache_control is None
    assert parsed.tools[0].name == "read_file"
    assert "path" in parsed.tools[0].parameters_canonical_json
    assert [m.role for m in parsed.messages] == ["user", "assistant", "user"]


def test_parse_ollama_chat_request() -> None:
    payload = {
        "model": "llama3.1:8b",
        "system": "Local assistant",
        "messages": [
            {"role": "system", "content": "Extra rule"},
            {"role": "user", "content": "Describe image", "images": ["aGVsbG8="]},
        ],
        "tools": [
            {
                "type": "function",
                "function": {"name": "calc", "description": "Math", "parameters": {}},
            }
        ],
        "options": {"temperature": 0},
    }
    parsed = parse_request_payload(json.dumps(payload).encode("utf-8"), endpoint="/api/chat")
    assert parsed.provider is ProviderFormat.OLLAMA_CHAT
    assert [b.text for b in parsed.system_blocks] == ["Local assistant", "Extra rule"]
    assert parsed.tools[0].name == "calc"
    assert "images" in parsed.messages[0].content


@pytest.mark.parametrize(
    ("raw", "expected_warning"),
    [
        (b"", "empty_request_body"),
        (b"\xff\xfe\xfd", "invalid_utf8_body"),
        (b"{bad json", "invalid_json_body"),
        (b"[1, 2, 3]", "non_object_json_root:list"),
        (b"null", "non_object_json_root:NoneType"),
    ],
)
def test_parse_malformed_request_payloads_never_raise(raw: bytes, expected_warning: str) -> None:
    parsed = parse_request_payload(raw, endpoint="/v1/chat/completions")
    assert parsed.provider is ProviderFormat.OPENAI_CHAT
    assert parsed.raw_prefix_bytes == raw
    assert parsed.parse_warnings == (expected_warning,)


def test_detect_provider_shape_fallbacks() -> None:
    assert detect_provider("/custom", {"anthropic_version": "2023-06-01"}) is (
        ProviderFormat.ANTHROPIC_MESSAGES
    )
    assert detect_provider("/custom", {"input": "hi", "instructions": "sys"}) is (
        ProviderFormat.OPENAI_RESPONSES
    )
    assert detect_provider("/custom", {"messages": [], "keep_alive": "5m"}) is (
        ProviderFormat.OLLAMA_CHAT
    )
    assert detect_provider("/custom", {"messages": [], "system": "hi", "max_tokens": 16}) is (
        ProviderFormat.ANTHROPIC_MESSAGES
    )
    assert detect_provider("/custom", {"messages": []}) is ProviderFormat.OPENAI_CHAT
    assert detect_provider("/custom", {}) is ProviderFormat.UNKNOWN


def test_extract_response_telemetry_all_providers() -> None:
    # OpenAI Chat
    openai_body = json.dumps(
        {
            "usage": {
                "prompt_tokens": 128,
                "completion_tokens": 24,
                "prompt_tokens_details": {"cached_tokens": 96},
            }
        }
    ).encode("utf-8")
    t_openai = extract_response_telemetry(openai_body, ProviderFormat.OPENAI_CHAT)
    assert t_openai is not None
    assert t_openai.prompt_tokens == 128
    assert t_openai.cached_tokens == 96
    assert t_openai.completion_tokens == 24
    assert t_openai.token_count_mode is TokenCountMode.BACKEND_REPORTED
    assert t_openai.cache_hit_ratio == pytest.approx(0.75)

    # llama.cpp timings via OpenAI-compatible endpoint
    llamacpp_body = json.dumps(
        {"timings": {"cache_n": 64, "prompt_n": 16, "predicted_n": 10}}
    ).encode("utf-8")
    t_llama = extract_response_telemetry(llamacpp_body, ProviderFormat.OPENAI_CHAT)
    assert t_llama is not None
    assert t_llama.prompt_tokens == 80
    assert t_llama.cached_tokens == 64
    assert t_llama.completion_tokens == 10
    assert t_llama.token_count_mode is TokenCountMode.BACKEND_REPORTED

    # OpenAI Responses
    resp_body = json.dumps(
        {
            "usage": {
                "input_tokens": 200,
                "output_tokens": 30,
                "input_tokens_details": {"cached_tokens": 128},
            }
        }
    ).encode("utf-8")
    t_resp = extract_response_telemetry(resp_body, ProviderFormat.OPENAI_RESPONSES)
    assert t_resp is not None
    assert t_resp.prompt_tokens == 200
    assert t_resp.cached_tokens == 128
    assert t_resp.completion_tokens == 30

    # Anthropic Messages: prompt_tokens = input + cache_read + cache_creation
    anth_body = json.dumps(
        {
            "usage": {
                "input_tokens": 20,
                "cache_read_input_tokens": 64,
                "cache_creation_input_tokens": 16,
                "output_tokens": 12,
            }
        }
    ).encode("utf-8")
    t_anth = extract_response_telemetry(anth_body, ProviderFormat.ANTHROPIC_MESSAGES)
    assert t_anth is not None
    assert t_anth.prompt_tokens == 100
    assert t_anth.cached_tokens == 64
    assert t_anth.cache_creation_tokens == 16
    assert t_anth.completion_tokens == 12

    # Ollama without cache_n MUST keep cached_tokens as None (honesty)
    ollama_body = json.dumps({"prompt_eval_count": 48, "eval_count": 9}).encode("utf-8")
    t_ollama = extract_response_telemetry(ollama_body, ProviderFormat.OLLAMA_CHAT)
    assert t_ollama is not None
    assert t_ollama.prompt_tokens == 48
    assert t_ollama.cached_tokens is None
    assert t_ollama.completion_tokens == 9
    assert t_ollama.cache_hit_ratio is None

    # Invalid body returns None
    assert extract_response_telemetry(b"{broken", ProviderFormat.OPENAI_CHAT) is None


def test_sse_accumulator_anthropic_split_chunks_and_crlf() -> None:
    stream = (
        "event: message_start\r\n"
        'data: {"type":"message_start","message":{"usage":{"input_tokens":10,'
        '"cache_read_input_tokens":32,"cache_creation_input_tokens":8,"output_tokens":1}}}\r\n\r\n'
        "event: content_block_delta\r\n"
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"café"}}\r\n\r\n'
        "data: {malformed line ignored\r\n\r\n"
        "event: message_delta\r\n"
        'data: {"type":"message_delta","usage":{"output_tokens":15}}\r\n\r\n'
        "event: message_stop\r\n"
        'data: {"type":"message_stop"}\r\n\r\n'
    ).encode()

    acc = SSETelemetryAccumulator(ProviderFormat.ANTHROPIC_MESSAGES)
    content_flags = []
    # Split every 7 bytes to cut across lines and multi-byte UTF-8 chars
    for i in range(0, len(stream), 7):
        content_flags.append(acc.feed(stream[i : i + 7]))

    assert any(content_flags)
    tel = acc.finalize()
    assert tel is not None
    assert tel.prompt_tokens == 50
    assert tel.cached_tokens == 32
    assert tel.cache_creation_tokens == 8
    assert tel.completion_tokens == 15
    assert tel.token_count_mode is TokenCountMode.BACKEND_REPORTED


def test_sse_accumulator_openai_responses_and_ollama_ndjson() -> None:
    # OpenAI Chat with separate usage + timings chunks
    acc_chat = SSETelemetryAccumulator(ProviderFormat.OPENAI_CHAT)
    assert not acc_chat.feed(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')
    assert acc_chat.feed(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
    assert not acc_chat.feed(b'data: {"timings":{"cache_n":16,"prompt_n":8,"predicted_n":2}}\n\n')
    assert not acc_chat.feed(
        b'data: {"usage":{"prompt_tokens":24,"completion_tokens":2,'
        b'"prompt_tokens_details":{"cached_tokens":16}}}\n\n'
    )
    assert not acc_chat.feed(b"data: [DONE]\n\n")
    tel_chat = acc_chat.finalize()
    assert tel_chat is not None
    assert tel_chat.cached_tokens == 16
    assert tel_chat.prompt_tokens == 24

    # OpenAI Responses
    acc_resp = SSETelemetryAccumulator(ProviderFormat.OPENAI_RESPONSES)
    assert acc_resp.feed(
        b"event: response.output_text.delta\n"
        b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
    )
    assert not acc_resp.feed(
        b"event: response.completed\n"
        b'data: {"type":"response.completed","response":{"usage":'
        b'{"input_tokens":60,"output_tokens":5,"input_tokens_details":{"cached_tokens":48}}}}\n\n'
    )
    tel_resp = acc_resp.finalize()
    assert tel_resp is not None
    assert tel_resp.prompt_tokens == 60
    assert tel_resp.cached_tokens == 48
    assert tel_resp.completion_tokens == 5

    # Ollama NDJSON without trailing newline
    acc_ollama = SSETelemetryAccumulator(ProviderFormat.OLLAMA_CHAT)
    assert acc_ollama.feed(b'{"message":{"role":"assistant","content":"hi"},"done":false}\n')
    assert not acc_ollama.feed(b'{"done":true,"prompt_eval_count":33,"eval_count":4}')
    tel_ollama = acc_ollama.finalize()
    assert tel_ollama is not None
    assert tel_ollama.prompt_tokens == 33
    assert tel_ollama.cached_tokens is None
    assert tel_ollama.completion_tokens == 4


def test_tokenizer_honesty_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_tiktoken_exact_model("gpt-4o")
    assert is_tiktoken_exact_model("gpt-4o-mini")
    assert is_tiktoken_exact_model("o1-mini")
    assert is_tiktoken_exact_model("o3")
    assert is_tiktoken_exact_model("text-embedding-3-small")
    assert not is_tiktoken_exact_model("claude-3-5-sonnet-20241022")
    assert not is_tiktoken_exact_model("llama3.1:8b")
    assert not is_tiktoken_exact_model("qwen2.5:14b")
    assert not is_tiktoken_exact_model("adapter")
    assert not is_tiktoken_exact_model(None)

    assert estimate_tokens_heuristic("") == 0
    assert estimate_tokens_heuristic("a") == 1
    assert estimate_tokens_heuristic("abcdefgh") == 2

    # Non-OpenAI models must ALWAYS be marked ESTIMATED_CHAR_HEURISTIC
    claude_res = count_tokens("Hello world", model="claude-3-5-sonnet-20241022")
    assert claude_res.mode is TokenCountMode.ESTIMATED_CHAR_HEURISTIC
    assert claude_res.encoding_name is None

    # OpenAI model with explicit fake tiktoken (avoids network BPE downloads in CI)
    class _FakeEnc:
        name = "o200k_base"

        def encode(self, text: str) -> list[int]:
            return list(range(len(text.split())))

    fake_tiktoken = types.ModuleType("tiktoken")
    fake_tiktoken.encoding_for_model = lambda _m: _FakeEnc()  # type: ignore[attr-defined]
    tokenizer_mod._load_tiktoken_encoding.cache_clear()
    monkeypatch.setitem(sys.modules, "tiktoken", fake_tiktoken)

    exact_res = count_tokens("one two three", model="gpt-4o")
    assert exact_res.mode is TokenCountMode.EXACT_TIKTOKEN
    assert exact_res.count == 3
    assert exact_res.encoding_name == "o200k_base"

    disabled_res = count_tokens("one two three", model="gpt-4o", allow_tiktoken=False)
    assert disabled_res.mode is TokenCountMode.ESTIMATED_CHAR_HEURISTIC

    # Fallback when tiktoken fails (e.g. offline BPE download)
    def _boom(_model: str) -> object:
        raise OSError("offline")

    tokenizer_mod._load_tiktoken_encoding.cache_clear()
    monkeypatch.setattr(tokenizer_mod, "_load_tiktoken_encoding", _boom)
    fallback_res = count_tokens("one two three", model="gpt-4o")
    assert fallback_res.mode is TokenCountMode.ESTIMATED_CHAR_HEURISTIC
    assert fallback_res.count == estimate_tokens_heuristic("one two three")


def test_captured_turn_and_divergence_models_round_trip() -> None:
    payload = parse_request_payload(
        canonical_json({"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}).encode(
            "utf-8"
        ),
        endpoint="/v1/chat/completions",
    )
    turn = CapturedTurn(
        turn_id="turn-1",
        session_id="sess-1",
        seq_num=1,
        timestamp_utc="2026-12-27T00:00:00+00:00",
        provider=ProviderFormat.OPENAI_CHAT,
        endpoint="/v1/chat/completions",
        model="gpt-4o",
        ttft_ms=12.5,
        total_latency_ms=48.0,
        status_code=200,
        streamed=True,
        request_raw_json='{"model":"gpt-4o"}',
        normalized_payload=payload,
        telemetry=CacheTelemetry(
            prompt_tokens=32,
            cached_tokens=16,
            completion_tokens=4,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
            raw_usage_json='{"prompt_tokens":32}',
        ),
        proxy_error=None,
    )
    restored = CapturedTurn.from_dict(turn.to_dict())
    assert restored == turn
    assert restored.normalized_payload is not None
    assert restored.normalized_payload.raw_prefix_bytes == payload.raw_prefix_bytes

    report = DivergenceReport(
        turn_id="turn-2",
        previous_turn_id="turn-1",
        alignment=BlockAlignment(block_size=16, first_divergent_block=0),
        root_causes=(RootCauseCode.VOLATILE_SYSTEM_FIELD,),
        summary="Timestamp mutated in system prompt",
        recommendation="Move timestamps out of system prompt",
    )
    assert report.alignment.block_size == 16
    assert report.root_causes == (RootCauseCode.VOLATILE_SYSTEM_FIELD,)


def test_anthropic_prefix_order_top_level_cache_control_and_runtime_options() -> None:
    anth_payload = {
        "model": "claude-3-5-sonnet-20241022",
        "max_tokens": 64,
        "cache_control": {"type": "ephemeral"},
        "tool_choice": {"type": "auto"},
        "thinking": {"type": "enabled", "budget_tokens": 1024},
        "output_config": {"effort": "high"},
        "system": "System policy",
        "tools": [{"name": "lookup", "description": "L", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "hi"}],
    }
    parsed = parse_request_payload(
        json.dumps(anth_payload).encode("utf-8"),
        endpoint="/v1/messages",
    )
    assert parsed.has_cache_control is True
    lines = parsed.raw_prefix_bytes.decode("utf-8").splitlines()
    assert lines[0].startswith("TOOL:")
    assert lines[1].startswith("SYS:")
    assert lines[2].startswith("MSG:")
    opts = dict(parsed.runtime_options)
    assert "tool_choice" in opts
    assert "thinking" in opts
    assert opts["output_config.effort"] == '"high"'

    ollama_payload = {
        "model": "qwen2.5:3b",
        "keep_alive": "30m",
        "options": {"num_ctx": 8192, "num_gpu": 1},
        "messages": [{"role": "user", "content": "hi"}],
    }
    ol = parse_request_payload(json.dumps(ollama_payload).encode("utf-8"), endpoint="/api/chat")
    ol_opts = dict(ol.runtime_options)
    assert ol_opts["options.num_ctx"] == "8192"
    assert ol_opts["options.num_gpu"] == "1"
    assert ol_opts["keep_alive"] == '"30m"'

    oa_payload = {
        "model": "gpt-4o-mini",
        "tool_choice": "required",
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": "hi"}],
    }
    oa = parse_request_payload(
        json.dumps(oa_payload).encode("utf-8"), endpoint="/v1/chat/completions"
    )
    oa_opts = dict(oa.runtime_options)
    assert oa_opts["tool_choice"] == '"required"'
    assert "response_format_hash" in oa_opts


def test_gemini_parser_telemetry_sse_and_2026_contracts() -> None:
    gemini_req = {
        "systemInstruction": {"parts": [{"text": "Be concise and accurate."}]},
        "cachedContent": "cachedContents/abc123",
        "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
        "tools": [
            {
                "functionDeclarations": [
                    {
                        "name": "lookup_doc",
                        "description": "Find docs",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {"query": {"type": "STRING"}},
                        },
                    }
                ]
            }
        ],
        "contents": [
            {"role": "user", "parts": [{"text": "Search cache"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "lookup_doc", "args": {}}}]},
        ],
    }
    parsed = parse_request_payload(
        json.dumps(gemini_req).encode("utf-8"),
        endpoint="/v1beta/models/gemini-2.5-flash:generateContent?key=secret",
    )
    assert parsed.provider is ProviderFormat.GEMINI_GENERATE
    assert parsed.model == "gemini-2.5-flash"
    assert [b.text for b in parsed.system_blocks] == ["Be concise and accurate."]
    assert parsed.tools[0].name == "lookup_doc"
    assert len(parsed.messages) == 2
    g_opts = dict(parsed.runtime_options)
    assert g_opts["cached_content"] == '"cachedContents/abc123"'
    assert "tool_config" in g_opts

    # Non-streaming telemetry (with thoughtsTokenCount)
    g_body = json.dumps(
        {
            "usageMetadata": {
                "promptTokenCount": 512,
                "cachedContentTokenCount": 384,
                "candidatesTokenCount": 20,
                "thoughtsTokenCount": 12,
            }
        }
    ).encode("utf-8")
    g_tel = extract_response_telemetry(g_body, ProviderFormat.GEMINI_GENERATE)
    assert g_tel is not None
    assert g_tel.prompt_tokens == 512
    assert g_tel.cached_tokens == 384
    assert g_tel.completion_tokens == 32
    assert g_tel.token_count_mode is TokenCountMode.BACKEND_REPORTED

    # Missing cachedContentTokenCount stays None (honesty)
    g_no_cache = json.dumps({"usageMetadata": {"promptTokenCount": 100}}).encode("utf-8")
    g_tel_nc = extract_response_telemetry(g_no_cache, ProviderFormat.GEMINI_GENERATE)
    assert g_tel_nc is not None
    assert g_tel_nc.cached_tokens is None

    # SSE stream accumulator
    acc = SSETelemetryAccumulator(ProviderFormat.GEMINI_GENERATE)
    assert acc.feed(b'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}\n\n')
    assert not acc.feed(
        b'data: {"candidates":[{"finishReason":"STOP"}],"usageMetadata":'
        b'{"promptTokenCount":256,"cachedContentTokenCount":192,"candidatesTokenCount":5}}\n\n'
    )
    sse_tel = acc.finalize()
    assert sse_tel is not None
    assert sse_tel.prompt_tokens == 256
    assert sse_tel.cached_tokens == 192
    assert sse_tel.completion_tokens == 5

    # OpenAI 2026 cache fields + llama.cpp cache_prompt / id_slot
    oa26 = parse_request_payload(
        json.dumps(
            {
                "model": "gpt-5",
                "prompt_cache_key": "agent-slot-1",
                "prompt_cache_retention": "24h",
                "prompt_cache_options": {"ttl": "24h"},
                "cache_prompt": False,
                "id_slot": 0,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode("utf-8"),
        endpoint="/v1/chat/completions",
    )
    oa26_opts = dict(oa26.runtime_options)
    assert oa26_opts["prompt_cache_key"] == '"agent-slot-1"'
    assert oa26_opts["prompt_cache_retention"] == '"24h"'
    assert "prompt_cache_options" in oa26_opts
    assert oa26_opts["cache_prompt"] == "false"
    assert oa26_opts["id_slot"] == "0"

    # Anthropic breakpoint metadata: ttl + trailing uncached tool_results
    anth_bp = parse_request_payload(
        json.dumps(
            {
                "model": "claude-3-5-sonnet-20241022",
                "max_tokens": 64,
                "system": [
                    {
                        "type": "text",
                        "text": "Policy",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ],
                "tools": [
                    {
                        "name": "t1",
                        "input_schema": {"type": "object"},
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "1", "content": "res1"},
                            {"type": "tool_result", "tool_use_id": "2", "content": "res2"},
                        ],
                    }
                ],
            }
        ).encode("utf-8"),
        endpoint="/v1/messages",
    )
    assert [(b.location, b.ttl) for b in anth_bp.cache_breakpoints] == [
        ("tools[0]", "5m"),
        ("system[0]", "1h"),
    ]
    assert anth_bp.uncached_trailing_tool_results == 2


def test_sse_accumulator_caps_buffer_at_1_mib_and_recovers() -> None:
    max_bytes = 1024 * 1024
    acc_single = SSETelemetryAccumulator(ProviderFormat.OPENAI_CHAT)
    huge_line = b"data: " + (b"x" * (max_bytes + 50_000))
    assert not acc_single.feed(huge_line)
    assert acc_single.buffer_overflowed is True
    assert len(acc_single._buffer.encode("utf-8")) <= max_bytes
    assert not acc_single.feed(b"more-tail-without-newline\n")
    assert acc_single.feed(
        b'data: {"choices":[{"delta":{"content":"ok"}}],'
        b'"usage":{"prompt_tokens":42,"completion_tokens":3,'
        b'"prompt_tokens_details":{"cached_tokens":32}}}\n\n'
    )
    tel_single = acc_single.finalize()
    assert tel_single is not None
    assert tel_single.prompt_tokens == 42
    assert tel_single.cached_tokens == 32
    assert tel_single.completion_tokens == 3

    acc_chunked = SSETelemetryAccumulator(ProviderFormat.OPENAI_CHAT)
    chunk = b"y" * (128 * 1024)
    for _ in range(12):
        assert not acc_chunked.feed(chunk)
        assert len(acc_chunked._buffer.encode("utf-8")) <= max_bytes
    assert acc_chunked.buffer_overflowed is True
    acc_chunked.feed(b"\n")
    assert acc_chunked.feed(
        b'data: {"choices":[{"delta":{"content":"recovered"}}],'
        b'"usage":{"prompt_tokens":64,"completion_tokens":4}}\n\n'
    )
    tel_chunked = acc_chunked.finalize()
    assert tel_chunked is not None
    assert tel_chunked.prompt_tokens == 64
    assert tel_chunked.completion_tokens == 4
