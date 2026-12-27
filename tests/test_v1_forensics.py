"""Tests for Hito 11 v1.0 forensics: MODEL_SWITCH, PARALLEL_COLD_RACE, json_path, TTL shield."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from kvseam.analyzer import (
    calculate_turn_input_cost_usd,
    diff_turns,
    resolve_pricing,
    simulate_what_if,
)
from kvseam.models import (
    CacheTelemetry,
    CapturedTurn,
    ProviderFormat,
    RootCauseCode,
    SSETelemetryAccumulator,
    TokenCountMode,
    extract_response_telemetry,
    parse_request_payload,
    redact_normalized_payload,
)
from kvseam.store import SCHEMA_VERSION, SessionStore


def _make_turn(
    seq: int,
    payload: dict[str, Any],
    *,
    ts: str,
    provider: ProviderFormat = ProviderFormat.ANTHROPIC_MESSAGES,
    endpoint: str = "/v1/messages",
    model: str = "claude-3-5-sonnet-20241022",
    prompt_tokens: int = 1280,
    cached_tokens: int | None = 0,
    cache_creation_tokens: int | None = None,
    cache_creation_5m: int | None = None,
    cache_creation_1h: int | None = None,
    ttft_ms: float | None = 1200.0,
    load_duration_ms: float | None = None,
) -> CapturedTurn:
    raw = json.dumps(payload, sort_keys=False, separators=(",", ":"))
    norm = parse_request_payload(raw.encode("utf-8"), endpoint=endpoint, provider=provider)
    return CapturedTurn(
        turn_id=f"v1-{seq}",
        session_id="v1-sess",
        seq_num=seq,
        timestamp_utc=ts,
        provider=provider,
        endpoint=endpoint,
        model=model,
        ttft_ms=ttft_ms,
        total_latency_ms=(ttft_ms or 0.0) + 50.0,
        status_code=200,
        streamed=True,
        request_raw_json=raw,
        normalized_payload=norm,
        telemetry=CacheTelemetry(
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            cache_creation_tokens=cache_creation_tokens,
            completion_tokens=16,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
            load_duration_ms=load_duration_ms,
            cache_creation_5m_tokens=cache_creation_5m,
            cache_creation_1h_tokens=cache_creation_1h,
        ),
    )


def test_model_switch_and_parallel_cold_race_without_duplicate_eviction() -> None:
    payload = {
        "model": "claude-3-5-sonnet-20241022",
        "system": [
            {"type": "text", "text": "Static policy " * 80, "cache_control": {"type": "ephemeral"}}
        ],
        "messages": [{"role": "user", "content": "Review patch"}],
    }
    t1 = _make_turn(1, payload, ts="2026-12-27T00:00:00.000Z", model="claude-3-5-sonnet-20241022")
    t2_switch = _make_turn(
        2,
        {**payload, "model": "claude-opus-4-20250514"},
        ts="2026-12-27T00:00:10.000Z",
        model="claude-opus-4-20250514",
        cached_tokens=0,
    )
    rep_switch = diff_turns(t1, t2_switch)
    assert rep_switch.root_causes == (RootCauseCode.MODEL_SWITCH,)
    assert rep_switch.json_path == "$.model"
    assert rep_switch.evicted_tokens > 0
    assert RootCauseCode.SERVER_EVICTION_SUSPECTED not in rep_switch.root_causes

    # Parallel cold race: dispatched 300ms after t1 whose TTFT is 1200ms
    t2_race = _make_turn(
        2,
        payload,
        ts="2026-12-27T00:00:00.300Z",
        model="claude-3-5-sonnet-20241022",
        cached_tokens=0,
    )
    rep_race = diff_turns(t1, t2_race)
    assert rep_race.root_causes == (RootCauseCode.PARALLEL_COLD_RACE,)
    assert rep_race.evicted_tokens > 0
    assert RootCauseCode.SERVER_EVICTION_SUSPECTED not in rep_race.root_causes
    assert "parallel sub-agent" in rep_race.recommendation


def test_speed_cache_salt_previous_response_id_drift_and_redaction() -> None:
    base_anth = {
        "model": "claude-sonnet-4-20250514",
        "system": [{"type": "text", "text": "Rules " * 40, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": "hi"}],
        "speed": "standard",
    }
    t1 = _make_turn(1, base_anth, ts="2026-12-27T00:00:00Z", model="claude-sonnet-4-20250514")
    t2 = _make_turn(
        2,
        {**base_anth, "speed": "fast"},
        ts="2026-12-27T00:00:10Z",
        model="claude-sonnet-4-20250514",
    )
    rep_speed = diff_turns(t1, t2)
    assert rep_speed.root_causes == (RootCauseCode.RUNNER_OPTIONS_DRIFT,)
    assert rep_speed.json_path == "$.speed"
    assert "speed" in rep_speed.recommendation

    base_oai = {
        "model": "gpt-4o",
        "input": "hello",
        "cache_salt": "secret-tenant-salt-1",
        "previous_response_id": "resp_secret_prev_1",
    }
    o1 = _make_turn(
        1,
        base_oai,
        ts="2026-12-27T00:00:00Z",
        provider=ProviderFormat.OPENAI_RESPONSES,
        endpoint="/v1/responses",
        model="gpt-4o",
    )
    o2 = _make_turn(
        2,
        {**base_oai, "cache_salt": "secret-tenant-salt-2"},
        ts="2026-12-27T00:00:10Z",
        provider=ProviderFormat.OPENAI_RESPONSES,
        endpoint="/v1/responses",
        model="gpt-4o",
    )
    rep_salt = diff_turns(o1, o2)
    assert rep_salt.root_causes == (RootCauseCode.RUNNER_OPTIONS_DRIFT,)
    assert rep_salt.json_path == "$.cache_salt"
    assert "cache_salt" in rep_salt.recommendation

    assert o1.normalized_payload is not None
    redacted = redact_normalized_payload(o1.normalized_payload)
    opts = dict(redacted.runtime_options)
    assert opts["cache_salt"].startswith("sha256:")
    assert "secret-tenant-salt-1" not in opts["cache_salt"]
    assert opts["previous_response_id"].startswith("sha256:")
    assert "resp_secret_prev_1" not in opts["previous_response_id"]


def test_local_ollama_ttl_shield_vs_explicit_override_and_cloud() -> None:
    payload = {
        "model": "qwen2.5:3b",
        "messages": [
            {"role": "system", "content": "Static local rules " * 40},
            {"role": "user", "content": "hello"},
        ],
    }
    t1 = _make_turn(
        1,
        payload,
        ts="2026-12-27T00:00:00Z",
        provider=ProviderFormat.OLLAMA_CHAT,
        endpoint="/api/chat",
        model="qwen2.5:3b",
        prompt_tokens=640,
        cached_tokens=0,
    )
    t2 = _make_turn(
        2,
        payload,
        ts="2026-12-27T00:06:40Z",  # 400s idle (>300s)
        provider=ProviderFormat.OLLAMA_CHAT,
        endpoint="/api/chat",
        model="qwen2.5:3b",
        prompt_tokens=640,
        cached_tokens=0,
    )
    # Without --ttl-seconds, local Ollama MUST NOT trigger CACHE_TTL_EXPIRED
    rep_default = diff_turns(t1, t2)
    assert RootCauseCode.CACHE_TTL_EXPIRED not in rep_default.root_causes
    assert rep_default.root_causes == (RootCauseCode.SERVER_EVICTION_SUSPECTED,)

    # With explicit --ttl-seconds 300, CACHE_TTL_EXPIRED IS emitted
    rep_override = diff_turns(t1, t2, ttl_seconds=300)
    assert rep_override.root_causes == (RootCauseCode.CACHE_TTL_EXPIRED,)

    # Cloud Anthropic after 400s idle DOES trigger CACHE_TTL_EXPIRED by default
    c_payload = {
        "model": "claude-3-5-sonnet-20241022",
        "system": [
            {"type": "text", "text": "Cloud rules " * 40, "cache_control": {"type": "ephemeral"}}
        ],
        "messages": [{"role": "user", "content": "hello"}],
    }
    c1 = _make_turn(1, c_payload, ts="2026-12-27T00:00:00Z", prompt_tokens=1280, cached_tokens=0)
    c2 = _make_turn(2, c_payload, ts="2026-12-27T00:06:40Z", prompt_tokens=1280, cached_tokens=0)
    assert diff_turns(c1, c2).root_causes == (RootCauseCode.CACHE_TTL_EXPIRED,)


def test_exact_json_path_for_system_tools_and_messages() -> None:
    tool_1 = {
        "name": "read_file",
        "description": "Read file",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }
    tool_2_key_order = {
        "name": "read_file",
        "description": "Read file",
        "input_schema": {"properties": {"path": {"type": "string"}}, "type": "object"},
    }
    base = {
        "model": "claude-3-5-sonnet-20241022",
        "system": [{"type": "text", "text": "Policy A"}],
        "tools": [tool_1],
        "messages": [{"role": "user", "content": "hello"}],
    }
    t1 = _make_turn(1, base, ts="2026-12-27T00:00:00Z")
    t_sys = _make_turn(
        2,
        {**base, "system": [{"type": "text", "text": "Policy B"}]},
        ts="2026-12-27T00:00:10Z",
    )
    assert diff_turns(t1, t_sys).json_path == "$.system[0]"

    t_tool = _make_turn(
        2,
        {**base, "tools": [tool_2_key_order]},
        ts="2026-12-27T00:00:10Z",
    )
    assert diff_turns(t1, t_tool).json_path == "$.tools[0].input_schema.type"

    t_msg = _make_turn(
        2,
        {**base, "messages": [{"role": "user", "content": "changed"}]},
        ts="2026-12-27T00:00:10Z",
    )
    assert diff_turns(t1, t_msg).json_path == "$.messages[0].content"


def test_five_token_anthropic_parsing_pricing_and_store_v6(tmp_path: Path) -> None:
    body = json.dumps(
        {
            "usage": {
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_input_tokens": 200,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 400,
                    "ephemeral_1h_input_tokens": 600,
                },
            }
        }
    ).encode("utf-8")
    tel = extract_response_telemetry(body, ProviderFormat.ANTHROPIC_MESSAGES)
    assert tel is not None
    assert tel.cache_creation_5m_tokens == 400
    assert tel.cache_creation_1h_tokens == 600
    assert tel.cache_creation_tokens == 1000
    assert tel.prompt_tokens == 1300

    # SSE accumulator extracts split 5m/1h tokens too
    acc = SSETelemetryAccumulator(ProviderFormat.ANTHROPIC_MESSAGES)
    sse_payload = {"type": "message_start", "message": {"usage": json.loads(body)["usage"]}}
    acc.feed(f"event: message_start\ndata: {json.dumps(sse_payload)}\n\n".encode())
    sse_tel = acc.finalize()
    assert sse_tel is not None
    assert sse_tel.cache_creation_5m_tokens == 400
    assert sse_tel.cache_creation_1h_tokens == 600

    pricing = resolve_pricing("claude-sonnet-4", ProviderFormat.ANTHROPIC_MESSAGES)
    assert pricing is not None
    # (100*1.0 + 200*0.1 + 400*1.25 + 600*2.0) * $3 / 1e6 = (100+20+500+1200)*3/1e6 = 0.00546
    cost = calculate_turn_input_cost_usd(tel, pricing)
    assert abs(cost - 0.00546) < 1e-8

    turn = _make_turn(
        1,
        {"model": "claude-sonnet-4-20250514", "messages": [{"role": "user", "content": "hi"}]},
        ts="2026-12-27T00:00:00Z",
        model="claude-sonnet-4-20250514",
        prompt_tokens=1300,
        cached_tokens=200,
        cache_creation_tokens=1000,
        cache_creation_5m=400,
        cache_creation_1h=600,
    )
    sim = simulate_what_if([turn])
    assert sim.est_actual_cost_usd is not None
    assert abs(sim.est_actual_cost_usd - 0.00546) < 1e-6

    db_file = tmp_path / "v6.sqlite"
    with SessionStore(db_file) as store:
        assert store.get_schema_version() == SCHEMA_VERSION == 6
        store.record_turn(turn)
        loaded = store.get_turn(turn.turn_id)
        assert loaded is not None
        assert loaded.telemetry.cache_creation_5m_tokens == 400
        assert loaded.telemetry.cache_creation_1h_tokens == 600
