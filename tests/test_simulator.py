"""Unit tests for the offline What-If prefix-fix simulator."""

from __future__ import annotations

import json
from typing import Any

from toknix.analyzer import simulate_what_if
from toknix.models import (
    CacheTelemetry,
    CapturedTurn,
    ProviderFormat,
    TokenCountMode,
    parse_request_payload,
)


def _make_turn(seq_num: int, payload: dict[str, Any]) -> CapturedTurn:
    raw = json.dumps(payload)
    norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/chat/completions")
    return CapturedTurn(
        turn_id=f"sim-{seq_num}",
        session_id="sim-sess",
        seq_num=seq_num,
        timestamp_utc=f"2026-12-27T00:00:{seq_num:02d}+00:00",
        provider=ProviderFormat.OPENAI_CHAT,
        endpoint="/v1/chat/completions",
        model="llama3.1:8b",
        ttft_ms=15.0,
        total_latency_ms=40.0,
        status_code=200,
        streamed=True,
        request_raw_json=raw,
        normalized_payload=norm,
        telemetry=CacheTelemetry(token_count_mode=TokenCountMode.ESTIMATED_CHAR_HEURISTIC),
    )


def test_simulator_rescues_volatile_system_tool_order_and_key_order() -> None:
    tool_alpha_1 = {
        "type": "function",
        "function": {
            "name": "alpha",
            "description": "Read repository files safely",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "max": {"type": "integer"}},
            },
        },
    }
    tool_alpha_2 = {
        "type": "function",
        "function": {
            "name": "alpha",
            "description": "Read repository files safely",
            "parameters": {
                "properties": {"max": {"type": "integer"}, "path": {"type": "string"}},
                "type": "object",
            },
        },
    }
    tool_beta = {
        "type": "function",
        "function": {
            "name": "beta",
            "description": "Search workspace symbols and references",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        },
    }
    sys_body = " ".join(f"instruction_{i}" for i in range(40))
    t1 = _make_turn(
        1,
        {
            "model": "llama3.1:8b",
            "messages": [
                {"role": "system", "content": f"ts=2026-12-27T00:00:01Z {sys_body}"},
                {"role": "user", "content": "first question"},
            ],
            "tools": [tool_beta, tool_alpha_1],
        },
    )
    t2 = _make_turn(
        2,
        {
            "model": "llama3.1:8b",
            "messages": [
                {"role": "system", "content": f"ts=2026-12-27T00:01:02Z {sys_body}"},
                {"role": "user", "content": "first question"},
                {"role": "assistant", "content": "first answer"},
                {"role": "user", "content": "second question"},
            ],
            "tools": [tool_alpha_2, tool_beta],
        },
    )

    sim = simulate_what_if([t1, t2], block_size=16)
    assert sim.baseline_wasted_tokens > 0
    assert sim.simulated_wasted_tokens == 0
    assert sim.tokens_rescued == sim.baseline_wasted_tokens
    assert sim.blocks_rescued == sim.baseline_invalidated_blocks
    assert sim.baseline_prefix_reuse_rate is not None
    assert sim.simulated_prefix_reuse_rate is not None
    assert sim.simulated_prefix_reuse_rate > sim.baseline_prefix_reuse_rate
    assert sim.is_estimated is True

    impacts = {i.fix_id: i for i in sim.fix_impacts}
    assert {"sort_tools", "canonicalize_tool_schemas", "stabilize_volatile_system"} == set(
        impacts.keys()
    )
    assert impacts["stabilize_volatile_system"].tokens_rescued > 0
