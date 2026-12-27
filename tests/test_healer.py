"""Unit and proxy E2E tests for opt-in --heal normalizer and fail-open behavior."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from mock_upstream import create_mock_upstream

from kvseam.proxy import ProxyConfig, create_proxy_app, heal_request_body
from kvseam.proxy import app as proxy_app_mod
from kvseam.store import SessionStore


def test_heal_sorts_tools_canonicalizes_schemas_and_preserves_special_fields() -> None:
    payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {
                "type": "function",
                "strict": True,
                "defer_loading": True,
                "input_examples": [{"city": "CDMX"}],
                "function": {
                    "name": "zeta",
                    "description": "Zeta",
                    "parameters": {
                        "properties": {"b": {"type": "integer"}, "a": {"type": "string"}},
                        "type": "object",
                    },
                },
            },
            {
                "type": "mcp_toolset",
                "server_label": "local_fs",
            },
            {
                "type": "function",
                "function": {
                    "name": "alpha",
                    "description": "Alpha",
                    "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
                },
            },
        ],
    }
    res = heal_request_body(json.dumps(payload).encode("utf-8"), endpoint="/v1/chat/completions")
    assert res.healed is True
    assert "sorted_tools" in res.actions
    assert "canonicalized_tool_schemas:2" in res.actions

    out = json.loads(res.body.decode("utf-8"))
    names = [t.get("function", {}).get("name") or t.get("type") for t in out["tools"]]
    assert names == ["alpha", "zeta", "mcp_toolset"]
    zeta = out["tools"][1]
    assert zeta["strict"] is True
    assert zeta["defer_loading"] is True
    assert zeta["input_examples"] == [{"city": "CDMX"}]
    assert list(zeta["function"]["parameters"].keys()) == ["properties", "type"]
    assert list(zeta["function"]["parameters"]["properties"].keys()) == ["a", "b"]


def test_heal_anthropic_transfers_trailing_breakpoint_and_skips_unsafe_cases() -> None:
    # Trailing breakpoint on last tool MUST move to the new last tool after sorting
    trailing_bp = {
        "model": "claude-3-5-sonnet-20241022",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {
                "name": "zebra",
                "description": "Z",
                "input_schema": {"properties": {"z": {"type": "string"}}, "type": "object"},
            },
            {
                "name": "alpha",
                "description": "A",
                "input_schema": {"type": "object"},
                "cache_control": {"type": "ephemeral"},
            },
        ],
    }
    res = heal_request_body(json.dumps(trailing_bp).encode("utf-8"), endpoint="/v1/messages")
    assert res.healed is True
    assert "preserved_anthropic_tool_breakpoint" in res.actions
    assert "sorted_tools" in res.actions
    out = json.loads(res.body.decode("utf-8"))
    assert [t["name"] for t in out["tools"]] == ["alpha", "zebra"]
    assert "cache_control" not in out["tools"][0]
    assert out["tools"][1]["cache_control"] == {"type": "ephemeral"}

    # Multiple breakpoints -> MUST skip sorting safely
    multi_bp = {
        "model": "claude-3-5-sonnet-20241022",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {
                "name": "zebra",
                "input_schema": {"type": "object"},
                "cache_control": {"type": "ephemeral"},
            },
            {
                "name": "alpha",
                "input_schema": {"type": "object"},
                "cache_control": {"type": "ephemeral"},
            },
        ],
    }
    raw_multi = json.dumps(multi_bp).encode("utf-8")
    res_multi = heal_request_body(raw_multi, endpoint="/v1/messages")
    assert res_multi.healed is False
    assert "skipped_tool_sort:multiple_cache_breakpoints" in res_multi.actions
    assert res_multi.body == raw_multi

    # Mid-array single breakpoint -> MUST skip sorting safely
    mid_bp = {
        "model": "claude-3-5-sonnet-20241022",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {
                "name": "zebra",
                "input_schema": {"type": "object"},
                "cache_control": {"type": "ephemeral"},
            },
            {"name": "alpha", "input_schema": {"type": "object"}},
        ],
    }
    raw_mid = json.dumps(mid_bp).encode("utf-8")
    res_mid = heal_request_body(raw_mid, endpoint="/v1/messages")
    assert res_mid.healed is False
    assert "skipped_tool_sort:mid_array_cache_breakpoint" in res_mid.actions
    assert res_mid.body == raw_mid


async def test_proxy_heal_rescues_cache_and_remains_fail_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "heal.sqlite"
    upstream_app, state = create_mock_upstream(block_size=16, max_blocks=64)
    proxy_app = create_proxy_app(
        ProxyConfig(
            upstream_url="http://mock.local",
            db_path=db_file,
            session_id="heal-sess",
            heal=True,
        ),
        transport=httpx.ASGITransport(app=upstream_app),
    )

    tool_a = {
        "type": "function",
        "function": {
            "name": "alpha",
            "description": "Search workspace files cleanly",
            "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
        },
    }
    tool_b = {
        "type": "function",
        "function": {
            "name": "beta",
            "description": "Read source file lines safely",
            "parameters": {"properties": {"p": {"type": "string"}}, "type": "object"},
        },
    }
    sys_text = " ".join(f"rule_{i}" for i in range(20))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
    ) as client:
        r1 = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "messages": [
                    {"role": "system", "content": sys_text},
                    {"role": "user", "content": "one"},
                ],
                "tools": [tool_b, tool_a],
            },
        )
        r2 = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "messages": [
                    {"role": "system", "content": sys_text},
                    {"role": "user", "content": "one"},
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "two"},
                ],
                "tools": [tool_a, tool_b],
            },
        )
        assert r1.status_code == 200
        assert r2.status_code == 200

        # Force healer crash -> proxy MUST fail-open and forward raw bytes untouched
        def _boom(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("healer boom")

        monkeypatch.setattr(proxy_app_mod, "heal_request_body", _boom)
        raw_req = json.dumps(
            {
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "fallback"}],
            }
        ).encode("utf-8")
        r3 = await client.post(
            "/v1/chat/completions",
            content=raw_req,
            headers={"content-type": "application/json"},
        )
        assert r3.status_code == 200
        assert state.requests[-1].body == raw_req

    with SessionStore(db_file) as store:
        turns = store.list_turns("heal-sess")
        assert len(turns) == 3
        assert turns[0].healed is True
        assert "sorted_tools" in turns[0].heal_actions
        assert turns[1].telemetry.cached_tokens is not None
        assert turns[1].telemetry.cached_tokens >= 16
        assert turns[2].healed is False
        assert turns[2].proxy_error is not None
        assert "healer boom" in turns[2].proxy_error
