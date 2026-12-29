"""Unit tests for the offline What-If prefix-fix simulator."""

from __future__ import annotations

import json
from typing import Any

from kvseam.analyzer import simulate_what_if
from kvseam.models import (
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

    # Local Ollama MUST return None for all USD estimates by default
    assert sim.est_actual_cost_usd is None
    assert sim.est_savings_usd is None
    assert sim.ttl_simulation is not None
    assert sim.ttl_simulation.recommendation == "not_applicable_local"

    # Explicit --input-price override unlocks USD estimates even for local runs
    sim_priced = simulate_what_if([t1, t2], block_size=16, input_price_per_mtok=2.0)
    assert sim_priced.est_actual_cost_usd is not None
    assert sim_priced.est_savings_usd is not None
    assert sim_priced.est_savings_usd > 0


def test_simulator_ttl_5m_vs_1h_upgrade_vs_stay() -> None:
    def _claude_turn(seq: int, ts: str) -> CapturedTurn:
        payload = {
            "model": "claude-3-5-sonnet-20241022",
            "system": " ".join(f"rule_{i}" for i in range(40)),
            "messages": [{"role": "user", "content": "analyze"}],
        }
        raw = json.dumps(payload)
        norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/messages")
        return CapturedTurn(
            turn_id=f"cl-{seq}",
            session_id="cl-sess",
            seq_num=seq,
            timestamp_utc=ts,
            provider=ProviderFormat.ANTHROPIC_MESSAGES,
            endpoint="/v1/messages",
            model="claude-3-5-sonnet-20241022",
            ttft_ms=50.0,
            total_latency_ms=120.0,
            status_code=200,
            streamed=True,
            request_raw_json=raw,
            normalized_payload=norm,
            telemetry=CacheTelemetry(
                prompt_tokens=4000,
                cached_tokens=0,
                completion_tokens=10,
                token_count_mode=TokenCountMode.BACKEND_REPORTED,
            ),
        )

    # Repeated 10-minute idle gaps -> 1h TTL avoids rewrites and saves money
    slow_turns = [
        _claude_turn(1, "2026-12-27T00:00:00+00:00"),
        _claude_turn(2, "2026-12-27T00:10:00+00:00"),
        _claude_turn(3, "2026-12-27T00:20:00+00:00"),
        _claude_turn(4, "2026-12-27T00:30:00+00:00"),
    ]
    sim_slow = simulate_what_if(slow_turns, block_size=16)
    assert sim_slow.ttl_simulation is not None
    assert sim_slow.ttl_simulation.pauses_between_5m_and_1h == 3
    assert sim_slow.ttl_simulation.recommendation == "upgrade_1h"
    assert sim_slow.ttl_simulation.est_savings_1h_usd is not None
    assert sim_slow.ttl_simulation.est_savings_1h_usd > 0

    # Rapid session (<5m gaps) -> 5m TTL is strictly cheaper
    fast_turns = [
        _claude_turn(1, "2026-12-27T00:00:00+00:00"),
        _claude_turn(2, "2026-12-27T00:00:30+00:00"),
        _claude_turn(3, "2026-12-27T00:01:00+00:00"),
    ]
    sim_fast = simulate_what_if(fast_turns, block_size=16)
    assert sim_fast.ttl_simulation is not None
    assert sim_fast.ttl_simulation.pauses_between_5m_and_1h == 0
    assert sim_fast.ttl_simulation.recommendation == "stay_5m"


def test_simulator_actual_cost_uses_backend_telemetry_with_write_surcharge() -> None:
    payload = {
        "model": "claude-sonnet-4-20250514",
        "system": " ".join(f"rule_{i}" for i in range(40)),
        "messages": [{"role": "user", "content": "analyze"}],
    }
    raw = json.dumps(payload)
    norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/messages")
    t1 = CapturedTurn(
        turn_id="wc-1",
        session_id="wc",
        seq_num=1,
        timestamp_utc="2026-12-27T00:00:00+00:00",
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-sonnet-4-20250514",
        ttft_ms=50.0,
        total_latency_ms=100.0,
        status_code=200,
        streamed=True,
        request_raw_json=raw,
        normalized_payload=norm,
        telemetry=CacheTelemetry(
            prompt_tokens=1200,
            cached_tokens=0,
            cache_creation_tokens=1000,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
        ),
    )
    # Identical prefix on turn 2, but backend evicted and rewrote cache at 1.25x surcharge.
    t2 = CapturedTurn(
        turn_id="wc-2",
        session_id="wc",
        seq_num=2,
        timestamp_utc="2026-12-27T00:00:10+00:00",
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model="claude-sonnet-4-20250514",
        ttft_ms=50.0,
        total_latency_ms=100.0,
        status_code=200,
        streamed=True,
        request_raw_json=raw,
        normalized_payload=norm,
        telemetry=CacheTelemetry(
            prompt_tokens=1200,
            cached_tokens=0,
            cache_creation_tokens=1000,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
        ),
    )
    sim = simulate_what_if([t1, t2], block_size=16)
    # Per turn ($3/MTok input, 1.25x 5m write): (200 * 1.0 + 1000 * 1.25) * 3 / 1e6 = 0.00435
    # Two turns = 0.0087
    assert sim.est_actual_cost_usd is not None
    assert abs(sim.est_actual_cost_usd - 0.0087) < 1e-6
    assert sim.est_simulated_cost_usd is not None
    assert sim.est_savings_usd == 0.0
    assert abs((sim.est_actual_cost_usd - sim.est_simulated_cost_usd) - sim.est_savings_usd) < 1e-6


def test_simulator_counterfactual_telemetry_sanitization_and_cost_identity() -> None:
    import copy

    from kvseam.analyzer import analyze_session
    from kvseam.analyzer.simulator import _sanitize_counterfactual_telemetry, _transform_turns
    from kvseam.models import RootCauseCode
    from kvseam.report.demo import build_demo_turns

    # 1. Full 8-turn demo trace: reuse strictly rises, cost identity holds, originals untouched.
    session_id, demo_turns = build_demo_turns()
    snapshot = copy.deepcopy(demo_turns)
    sim = simulate_what_if(demo_turns, session_id=session_id, block_size=16)

    assert demo_turns == snapshot  # Original turn/telemetry objects never mutated
    assert sim.tokens_rescued > 0
    assert sim.baseline_prefix_reuse_rate is not None
    assert sim.simulated_prefix_reuse_rate is not None
    assert sim.simulated_prefix_reuse_rate > sim.baseline_prefix_reuse_rate
    for impact in sim.fix_impacts:
        if impact.tokens_rescued > 0:
            assert impact.simulated_prefix_reuse_rate is not None
            assert impact.simulated_prefix_reuse_rate > sim.baseline_prefix_reuse_rate

    assert sim.est_actual_cost_usd is not None
    assert sim.est_simulated_cost_usd is not None
    assert sim.est_savings_usd is not None
    assert 0.0 <= sim.est_simulated_cost_usd <= sim.est_actual_cost_usd
    assert (
        abs(round(sim.est_actual_cost_usd - sim.est_simulated_cost_usd, 6) - sim.est_savings_usd)
        < 1e-6
    )

    # Confirm payload-independent evictions (#6 interleaved, #7 cold race, #8 TTL) stay intact.
    baseline = analyze_session(demo_turns, session_id=session_id, block_size=16)
    combined = _transform_turns(
        demo_turns, sort_tools=True, canonicalize_schemas=True, stabilize_system=True
    )
    sanitized = _sanitize_counterfactual_telemetry(demo_turns, combined, baseline)
    by_seq = {t.seq_num: t for t in sanitized}
    assert by_seq[3].telemetry.cached_tokens is None  # partial hit cleared after repair
    assert by_seq[4].telemetry.cached_tokens is None  # zero hit cleared after repair
    assert by_seq[5].telemetry.cached_tokens is None  # child of repaired turn #4 cleared
    assert by_seq[6].telemetry.cached_tokens == 0  # interleaved eviction preserved
    assert by_seq[6].telemetry.cache_creation_tokens == 1440
    assert by_seq[7].telemetry.cached_tokens == 0  # parallel cold race preserved
    assert by_seq[8].telemetry.cached_tokens == 0  # TTL expiry preserved
    assert by_seq[8].telemetry.cache_creation_tokens == 1488

    sim_analysis = analyze_session(sanitized, session_id=session_id, block_size=16)
    sim_reps = {r.seq_num: r for r in sim_analysis.turn_reports}
    assert RootCauseCode.INTERLEAVED_REQUEST_EVICTION in sim_reps[6].root_causes
    assert RootCauseCode.PARALLEL_COLD_RACE in sim_reps[7].root_causes
    assert RootCauseCode.CACHE_TTL_EXPIRED in sim_reps[8].root_causes
    assert sim_reps[6].evicted_tokens > 0
    assert sim_reps[8].evicted_tokens > 0

    # 2. Unit case: volatile timestamp + cached_tokens=0, partial hit, child, and TTL expiry.
    base_sys = " ".join(f"rule_{i}" for i in range(60))

    def _anth(
        seq: int,
        ts: str,
        sys_txt: str,
        *,
        cached: int,
        created: int,
        extra_msg: str | None = None,
    ) -> CapturedTurn:
        msgs = [{"role": "user", "content": "start"}]
        if extra_msg:
            msgs.append({"role": "user", "content": extra_msg})
        payload = {
            "model": "claude-3-5-sonnet-20241022",
            "system": [{"type": "text", "text": sys_txt, "cache_control": {"type": "ephemeral"}}],
            "messages": msgs,
        }
        raw = json.dumps(payload)
        norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/messages")
        return CapturedTurn(
            turn_id=f"cf-{seq}",
            session_id="cf-sess",
            seq_num=seq,
            timestamp_utc=ts,
            provider=ProviderFormat.ANTHROPIC_MESSAGES,
            endpoint="/v1/messages",
            model="claude-3-5-sonnet-20241022",
            ttft_ms=20.0,
            total_latency_ms=40.0,
            status_code=200,
            streamed=True,
            request_raw_json=raw,
            normalized_payload=norm,
            telemetry=CacheTelemetry(
                prompt_tokens=1500,
                cached_tokens=cached,
                cache_creation_tokens=created,
                token_count_mode=TokenCountMode.BACKEND_REPORTED,
            ),
        )

    unit_turns = [
        _anth(
            1,
            "2026-12-27T00:00:00+00:00",
            f"{base_sys} ts=2026-12-27T00:00:00Z",
            cached=0,
            created=1400,
        ),
        _anth(
            2,
            "2026-12-27T00:00:10+00:00",
            f"{base_sys} ts=2026-12-27T00:00:10Z",
            cached=0,
            created=1400,
        ),
        _anth(
            3,
            "2026-12-27T00:00:20+00:00",
            f"{base_sys} ts=2026-12-27T00:00:20Z",
            cached=32,
            created=1360,
        ),
        _anth(
            4,
            "2026-12-27T00:00:30+00:00",
            f"{base_sys} ts=2026-12-27T00:00:20Z",
            cached=64,
            created=1300,
            extra_msg="follow",
        ),
        _anth(
            5,
            "2026-12-27T00:10:30+00:00",
            f"{base_sys} ts=2026-12-27T00:00:20Z",
            cached=0,
            created=1400,
            extra_msg="after-gap",
        ),
    ]
    unit_snap = copy.deepcopy(unit_turns)
    unit_sim = simulate_what_if(unit_turns, block_size=16)
    assert unit_turns == unit_snap
    assert unit_sim.tokens_rescued > 0
    assert unit_sim.baseline_prefix_reuse_rate is not None
    assert unit_sim.simulated_prefix_reuse_rate is not None
    assert unit_sim.simulated_prefix_reuse_rate > unit_sim.baseline_prefix_reuse_rate
    assert unit_sim.est_actual_cost_usd is not None
    assert unit_sim.est_simulated_cost_usd is not None
    assert unit_sim.est_savings_usd is not None
    assert (
        abs(
            round(unit_sim.est_actual_cost_usd - unit_sim.est_simulated_cost_usd, 6)
            - unit_sim.est_savings_usd
        )
        < 1e-6
    )
