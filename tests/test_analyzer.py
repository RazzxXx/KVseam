"""Unit tests for deterministic root-cause diagnostics and block-boundary X-Ray."""

from __future__ import annotations

import json
from typing import Any

import pytest

from kvseam.analyzer import (
    analyze_session,
    compute_block_alignment,
    diff_turns,
    strip_volatile_patterns,
)
from kvseam.models import (
    CacheTelemetry,
    CapturedTurn,
    ProviderFormat,
    RootCauseCode,
    TokenCountMode,
    parse_request_payload,
)


def _turn(
    seq_num: int,
    payload: dict[str, Any],
    *,
    provider: ProviderFormat = ProviderFormat.OLLAMA_CHAT,
    endpoint: str = "/api/chat",
    model: str = "llama3.1:8b",
    prompt_tokens: int | None = None,
    cached_tokens: int | None = None,
    load_duration_ms: float | None = None,
    ttft_ms: float | None = 20.0,
    raw_usage_json: str | None = None,
    session_id: str = "s-test",
) -> CapturedTurn:
    raw_str = json.dumps(payload)
    norm = parse_request_payload(raw_str.encode("utf-8"), endpoint=endpoint, provider=provider)
    return CapturedTurn(
        turn_id=f"t-{seq_num}",
        session_id=session_id,
        seq_num=seq_num,
        timestamp_utc=f"2026-12-27T00:00:{seq_num:02d}+00:00",
        provider=provider,
        endpoint=endpoint,
        model=model,
        ttft_ms=ttft_ms,
        total_latency_ms=(ttft_ms or 0.0) + 30.0,
        status_code=200,
        streamed=True,
        request_raw_json=raw_str,
        normalized_payload=norm,
        telemetry=CacheTelemetry(
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=8,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
            raw_usage_json=raw_usage_json,
            load_duration_ms=load_duration_ms,
        ),
    )


def _pad(prefix: str, words: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(words))


def test_strip_volatile_patterns() -> None:
    text = (
        "Now=2026-12-27T01:23:45.678Z id=550e8400-e29b-41d4-a716-446655440000 "
        "request_id=req_abc123 ts=1766800000 step 4"
    )
    cleaned, kinds = strip_volatile_patterns(text)
    assert "<TIMESTAMP>" in cleaned
    assert "<UUID>" in cleaned
    assert "<ID>" in cleaned
    assert "<UNIX_TS>" in cleaned
    assert "<N>" in cleaned
    assert "iso_timestamp" in kinds
    assert "uuid" in kinds
    assert "request_id" in kinds


def test_volatile_system_field_vs_system_prompt_swap() -> None:
    base = _pad("policy", 24)
    t1 = _turn(
        1,
        {
            "model": "llama3.1:8b",
            "messages": [
                {"role": "system", "content": f"{base} time=2026-12-27T00:00:01Z"},
                {"role": "user", "content": "hi"},
            ],
        },
    )
    t2 = _turn(
        2,
        {
            "model": "llama3.1:8b",
            "messages": [
                {"role": "system", "content": f"{base} time=2026-12-27T00:05:99Z"},
                {"role": "user", "content": "hi"},
            ],
        },
    )
    rep_vol = diff_turns(t1, t2, block_size=16)
    assert rep_vol.root_causes == (RootCauseCode.VOLATILE_SYSTEM_FIELD,)
    assert rep_vol.alignment.culprit_section == "system"
    assert rep_vol.alignment.is_estimated is True

    t3 = _turn(
        3,
        {
            "model": "llama3.1:8b",
            "messages": [
                {"role": "system", "content": "Completely different assistant instructions."},
                {"role": "user", "content": "hi"},
            ],
        },
    )
    rep_swap = diff_turns(t2, t3, block_size=16)
    assert rep_swap.root_causes == (RootCauseCode.SYSTEM_PROMPT_SWAP,)
    assert rep_swap.alignment.culprit_section == "system"


def test_interleaved_title_generator_eviction_not_false_double_swap() -> None:
    main_sys = "You are a senior Rust coding agent. " + _pad("rule", 20)
    t1 = _turn(
        1,
        {
            "model": "llama3.1:8b",
            "messages": [
                {"role": "system", "content": main_sys},
                {"role": "user", "content": "Inspect main.rs"},
            ],
        },
    )
    t2 = _turn(
        2,
        {
            "model": "llama3.1:8b",
            "messages": [
                {"role": "system", "content": "Generate a 3-word chat title."},
                {"role": "user", "content": "Inspect main.rs"},
            ],
        },
    )
    t3 = _turn(
        3,
        {
            "model": "llama3.1:8b",
            "messages": [
                {"role": "system", "content": main_sys},
                {"role": "user", "content": "Inspect main.rs"},
                {"role": "assistant", "content": "Reading..."},
                {"role": "user", "content": "Fix borrow error"},
            ],
        },
    )
    analysis = analyze_session([t1, t2, t3], block_size=16)
    assert RootCauseCode.SYSTEM_PROMPT_SWAP in analysis.turn_reports[0].root_causes
    assert RootCauseCode.INTERLEAVED_REQUEST_EVICTION not in analysis.turn_reports[0].root_causes
    assert RootCauseCode.INTERLEAVED_REQUEST_EVICTION in analysis.turn_reports[1].root_causes
    assert RootCauseCode.SYSTEM_PROMPT_SWAP not in analysis.turn_reports[1].root_causes
    assert analysis.turn_reports[1].compared_to_seq_num == 1


def test_tool_order_drift_and_schema_key_reorder_vs_semantic_mutation() -> None:
    tool_a = {
        "type": "function",
        "function": {
            "name": "alpha",
            "description": "Alpha tool",
            "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
        },
    }
    tool_b = {
        "type": "function",
        "function": {
            "name": "beta",
            "description": "Beta tool",
            "parameters": {"type": "object", "properties": {"y": {"type": "integer"}}},
        },
    }
    tool_a_reordered = {
        "type": "function",
        "function": {
            "name": "alpha",
            "description": "Alpha tool",
            "parameters": {"properties": {"x": {"type": "string"}}, "type": "object"},
        },
    }
    tool_a_mutated = {
        "type": "function",
        "function": {
            "name": "alpha",
            "description": "Alpha tool v2",
            "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
        },
    }

    t1 = _turn(
        1,
        {"model": "m", "messages": [{"role": "user", "content": "hi"}], "tools": [tool_a, tool_b]},
    )
    t2 = _turn(
        2,
        {"model": "m", "messages": [{"role": "user", "content": "hi"}], "tools": [tool_b, tool_a]},
    )
    rep_order = diff_turns(t1, t2)
    assert rep_order.root_causes == (RootCauseCode.TOOL_ORDER_DRIFT,)
    assert rep_order.alignment.culprit_section == "tools"

    t3 = _turn(
        3,
        {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [tool_a_reordered, tool_b],
        },
    )
    rep_key = diff_turns(t1, t3)
    assert rep_key.root_causes == (RootCauseCode.TOOL_SCHEMA_MUTATION,)
    assert any("key-order mutation" in d for d in rep_key.details)

    t4 = _turn(
        4,
        {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [tool_a_mutated, tool_b],
        },
    )
    rep_sem = diff_turns(t1, t4)
    assert rep_sem.root_causes == (RootCauseCode.TOOL_SCHEMA_MUTATION,)
    assert any("mutated" in d and "key-order" not in d for d in rep_sem.details)


def test_history_prefix_shift() -> None:
    t1 = _turn(
        1,
        {
            "model": "m",
            "messages": [
                {"role": "system", "content": "Static system"},
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "reply 1"},
                {"role": "user", "content": "turn 2"},
            ],
        },
    )
    t2 = _turn(
        2,
        {
            "model": "m",
            "messages": [
                {"role": "system", "content": "Static system"},
                {"role": "user", "content": "SUMMARY: earlier turn"},
                {"role": "user", "content": "turn 2"},
                {"role": "user", "content": "turn 3"},
            ],
        },
    )
    rep = diff_turns(t1, t2)
    assert rep.root_causes == (RootCauseCode.HISTORY_PREFIX_SHIFT,)
    assert rep.alignment.culprit_section == "messages"


def test_eviction_model_unloaded_and_anti_false_positive_filters() -> None:
    base_payload = {
        "model": "llama3.1:8b",
        "messages": [
            {"role": "system", "content": _pad("sys", 40)},
            {"role": "user", "content": _pad("usr", 40)},
        ],
    }

    # Ollama model unloaded eviction (high load_duration_ms)
    t1 = _turn(1, base_payload, prompt_tokens=160, cached_tokens=0, load_duration_ms=50.0)
    t2 = _turn(2, base_payload, prompt_tokens=160, cached_tokens=0, load_duration_ms=1500.0)
    assert diff_turns(t1, t2, block_size=16).root_causes == (RootCauseCode.MODEL_UNLOADED_EVICTION,)

    # Server eviction suspected (low load_duration_ms)
    t3 = _turn(3, base_payload, prompt_tokens=160, cached_tokens=0, load_duration_ms=10.0)
    assert diff_turns(t1, t3, block_size=16).root_causes == (
        RootCauseCode.SERVER_EVICTION_SUSPECTED,
    )

    # Filter 1: cached_tokens is None -> MUST NOT emit SERVER_EVICTION_SUSPECTED
    t_none = _turn(4, base_payload, prompt_tokens=160, cached_tokens=None)
    assert diff_turns(t1, t_none, block_size=16).root_causes == (RootCauseCode.NONE,)

    # Filter 2: OpenAI prompt_tokens < 1024 -> MUST NOT emit SERVER_EVICTION_SUSPECTED
    oa1 = _turn(
        1,
        base_payload,
        provider=ProviderFormat.OPENAI_CHAT,
        endpoint="/v1/chat/completions",
        model="gpt-4o",
        prompt_tokens=512,
        cached_tokens=0,
    )
    oa2 = _turn(
        2,
        base_payload,
        provider=ProviderFormat.OPENAI_CHAT,
        endpoint="/v1/chat/completions",
        model="gpt-4o",
        prompt_tokens=512,
        cached_tokens=0,
    )
    assert diff_turns(oa1, oa2, block_size=16).root_causes == (RootCauseCode.NONE,)

    # Filter 3: Anthropic without cache_control -> MUST NOT emit SERVER_EVICTION_SUSPECTED
    an1 = _turn(
        1,
        {
            "model": "claude-3-5-sonnet-20241022",
            "system": _pad("s", 120),
            "messages": [{"role": "user", "content": "hi"}],
        },
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-3-5-sonnet-20241022",
        prompt_tokens=2048,
        cached_tokens=0,
    )
    an2 = _turn(
        2,
        {
            "model": "claude-3-5-sonnet-20241022",
            "system": _pad("s", 120),
            "messages": [{"role": "user", "content": "hi"}],
        },
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-3-5-sonnet-20241022",
        prompt_tokens=2048,
        cached_tokens=0,
    )
    assert diff_turns(an1, an2, block_size=16).root_causes == (RootCauseCode.NONE,)


@pytest.mark.parametrize("block_size", [16, 32, 64])
def test_compute_block_alignment_supports_block_sizes(block_size: int) -> None:
    p1 = parse_request_payload(
        json.dumps(
            {"model": "llama3.1:8b", "messages": [{"role": "user", "content": _pad("w", 80)}]}
        ).encode(),
        endpoint="/api/chat",
    )
    p2 = parse_request_payload(
        json.dumps(
            {
                "model": "llama3.1:8b",
                "messages": [{"role": "user", "content": _pad("w", 80) + " extra"}],
            }
        ).encode(),
        endpoint="/api/chat",
    )
    al = compute_block_alignment(p1, p2, model="llama3.1:8b", block_size=block_size)
    assert al.block_size == block_size
    assert al.total_blocks >= al.reusable_blocks
    assert al.is_estimated is True


def test_runner_options_drift_and_anthropic_section_order() -> None:
    base_msgs = [
        {"role": "system", "content": _pad("sys", 32)},
        {"role": "user", "content": _pad("usr", 16)},
    ]
    ol1 = _turn(
        1,
        {"model": "qwen2.5:3b", "options": {"num_ctx": 4096}, "messages": base_msgs},
        prompt_tokens=160,
        cached_tokens=0,
        load_duration_ms=10.0,
    )
    ol2 = _turn(
        2,
        {"model": "qwen2.5:3b", "options": {"num_ctx": 8192}, "messages": base_msgs},
        prompt_tokens=160,
        cached_tokens=0,
        load_duration_ms=1200.0,
    )
    rep_ol = diff_turns(ol1, ol2, block_size=16)
    assert rep_ol.root_causes == (RootCauseCode.RUNNER_OPTIONS_DRIFT,)
    assert "num_ctx" in rep_ol.recommendation

    # Healthy cache hit despite option change must NOT trigger false positive
    ol3_hit = _turn(
        3,
        {"model": "qwen2.5:3b", "options": {"num_ctx": 8192}, "messages": base_msgs},
        prompt_tokens=160,
        cached_tokens=144,
        load_duration_ms=1.0,
    )
    assert diff_turns(ol1, ol3_hit, block_size=16).root_causes == (RootCauseCode.NONE,)

    # Anthropic: tools come before system in real cache prefix order
    an1 = _turn(
        1,
        {
            "model": "claude-3-5-sonnet-20241022",
            "cache_control": {"type": "ephemeral"},
            "system": "System A",
            "tools": [{"name": "t1", "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "hi"}],
        },
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-3-5-sonnet-20241022",
    )
    an2 = _turn(
        2,
        {
            "model": "claude-3-5-sonnet-20241022",
            "cache_control": {"type": "ephemeral"},
            "system": "System B",
            "tools": [{"name": "t2", "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "hi"}],
        },
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-3-5-sonnet-20241022",
    )
    rep_an = diff_turns(an1, an2)
    assert rep_an.alignment.culprit_section == "tools"

    # Top-level Anthropic cache_control counts as caching opt-in
    an_same1 = _turn(
        1,
        {
            "model": "claude-3-5-sonnet-20241022",
            "cache_control": {"type": "ephemeral"},
            "system": _pad("s", 120),
            "messages": [{"role": "user", "content": "hi"}],
        },
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-3-5-sonnet-20241022",
        prompt_tokens=2048,
        cached_tokens=0,
    )
    an_same2 = _turn(
        2,
        {
            "model": "claude-3-5-sonnet-20241022",
            "cache_control": {"type": "ephemeral"},
            "system": _pad("s", 120),
            "messages": [{"role": "user", "content": "hi"}],
        },
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-3-5-sonnet-20241022",
        prompt_tokens=2048,
        cached_tokens=0,
    )
    assert diff_turns(an_same1, an_same2).root_causes == (RootCauseCode.SERVER_EVICTION_SUSPECTED,)


def test_cache_ttl_expired_evicted_tokens_dedup_and_breakpoint_audit() -> None:
    from dataclasses import replace

    base_payload = {
        "model": "claude-3-5-sonnet-20241022",
        "cache_control": {"type": "ephemeral"},
        "system": _pad("sys", 120),
        "messages": [{"role": "user", "content": "hi"}],
    }
    t1 = replace(
        _turn(
            1,
            base_payload,
            provider=ProviderFormat.ANTHROPIC_MESSAGES,
            endpoint="/v1/messages",
            model="claude-3-5-sonnet-20241022",
            prompt_tokens=2048,
            cached_tokens=0,
        ),
        timestamp_utc="2026-12-27T00:00:00+00:00",
    )
    # 310s gap > 300s default 5m TTL -> CACHE_TTL_EXPIRED (no SERVER_EVICTION_SUSPECTED)
    t2_expired = replace(
        _turn(
            2,
            base_payload,
            provider=ProviderFormat.ANTHROPIC_MESSAGES,
            endpoint="/v1/messages",
            model="claude-3-5-sonnet-20241022",
            prompt_tokens=2048,
            cached_tokens=0,
        ),
        timestamp_utc="2026-12-27T00:05:10+00:00",
    )
    rep_exp = diff_turns(t1, t2_expired, block_size=16)
    assert rep_exp.root_causes == (RootCauseCode.CACHE_TTL_EXPIRED,)
    assert rep_exp.evicted_tokens == 2048
    assert RootCauseCode.SERVER_EVICTION_SUSPECTED not in rep_exp.root_causes

    # 120s gap <= 300s -> NOT CACHE_TTL_EXPIRED
    t2_fast = replace(t2_expired, timestamp_utc="2026-12-27T00:02:00+00:00")
    assert diff_turns(t1, t2_fast, block_size=16).root_causes == (
        RootCauseCode.SERVER_EVICTION_SUSPECTED,
    )

    # Interleaved eviction records evicted_tokens without SERVER_EVICTION_SUSPECTED duplicate
    main_payload = {
        "model": "llama3.1:8b",
        "messages": [
            {"role": "system", "content": _pad("main", 40)},
            {"role": "user", "content": "q1"},
        ],
    }
    aux_payload = {
        "model": "llama3.1:8b",
        "messages": [
            {"role": "system", "content": "Write a 3-word title."},
            {"role": "user", "content": "q1"},
        ],
    }
    i1 = _turn(1, main_payload, prompt_tokens=160, cached_tokens=0)
    i2 = _turn(2, aux_payload, prompt_tokens=32, cached_tokens=0)
    i3 = _turn(3, main_payload, prompt_tokens=160, cached_tokens=0)
    analysis = analyze_session([i1, i2, i3], block_size=16)
    ret_rep = analysis.turn_reports[1]
    assert ret_rep.root_causes == (RootCauseCode.INTERLEAVED_REQUEST_EVICTION,)
    assert ret_rep.evicted_tokens == 160
    assert analysis.total_evicted_tokens == 160
    # Denominator for interleaved eviction must use ancestor i1 (not tiny auxiliary i2),
    # and evicted turn i3 must NOT count as a reused hit.
    from kvseam.models import count_tokens

    i1_toks = count_tokens(
        i1.normalized_payload.raw_prefix_bytes.decode("utf-8"), model=i1.model
    ).count
    i2_toks = count_tokens(
        i2.normalized_payload.raw_prefix_bytes.decode("utf-8"), model=i2.model
    ).count
    assert i1_toks > i2_toks
    assert analysis.comparable_prior_tokens == i1_toks + i1_toks
    assert analysis.reused_prefix_tokens == 0
    assert analysis.prefix_reuse_rate == 0.0

    # TTL-expired evicted turn (evicted_tokens > 0) must NOT count as a reused hit.
    ttl_analysis = analyze_session([t1, t2_expired], block_size=16, ttl_seconds=300)
    assert ttl_analysis.turn_reports[0].evicted_tokens == 2048
    assert ttl_analysis.reused_prefix_tokens == 0
    assert ttl_analysis.prefix_reuse_rate == 0.0

    # BREAKPOINT_MISCONFIGURED: >4 breakpoints + trailing uncached tool_results
    bp_payload = {
        "model": "claude-3-5-sonnet-20241022",
        "system": [
            {"type": "text", "text": f"s{i}", "cache_control": {"type": "ephemeral"}}
            for i in range(5)
        ],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "1", "content": "a"},
                    {"type": "tool_result", "tool_use_id": "2", "content": "b"},
                ],
            }
        ],
    }
    b1 = _turn(
        1,
        bp_payload,
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-3-5-sonnet-20241022",
    )
    b2 = _turn(
        2,
        bp_payload,
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-3-5-sonnet-20241022",
    )
    bp_rep = diff_turns(b1, b2)
    assert RootCauseCode.BREAKPOINT_MISCONFIGURED in bp_rep.root_causes
    assert any("max 4" in d for d in bp_rep.details)

    # cache_prompt: false triggers RUNNER_OPTIONS_DRIFT
    cp1 = _turn(1, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    cp2 = _turn(
        2,
        {"model": "m", "cache_prompt": False, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert diff_turns(cp1, cp2).root_causes == (RootCauseCode.RUNNER_OPTIONS_DRIFT,)
    assert "cache_prompt" in diff_turns(cp1, cp2).recommendation
