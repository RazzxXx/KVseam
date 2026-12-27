"""Deterministic offline 8-turn synthetic demo trace for ``toknix demo`` and Pages."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from toknix.analyzer import SessionAnalysis, SimulationReport, analyze_session, simulate_what_if
from toknix.models import (
    CacheTelemetry,
    CapturedTurn,
    ProviderFormat,
    TokenCountMode,
    parse_request_payload,
)
from toknix.report.html import render_xray_html

DEMO_SESSION_ID = "synthetic-demo-coding-agent"
DEMO_MODEL = "claude-3-5-sonnet-20241022"

_BASE_SYSTEM = (
    "You are a senior software engineer working inside the payments-api repository. "
    "Follow these repository conventions strictly on every turn: "
    "(1) Prefer minimal, surgical edits over broad refactors and preserve existing public "
    "function signatures unless explicitly requested. "
    "(2) Run targeted pytest modules and type checks before declaring any fix complete. "
    "(3) Keep database migrations idempotent, backward-compatible, and safe for zero-downtime "
    "rollouts across read replicas. "
    "(4) Never log raw API keys, bearer tokens, cardholder PANs, or webhook signing secrets. "
    "(5) Quote exact file paths and line numbers when explaining root causes or test failures. "
    "(6) When modifying retry or idempotency logic, verify exponential backoff bounds, "
    "dead-letter handling, and duplicate-delivery guards in both unit and integration suites. "
    "(7) Use structured errors with stable machine-readable codes so upstream gateway clients "
    "can distinguish transient 5xx faults from permanent 4xx validation rejections."
)

_TOOL_READ_CANON: dict[str, Any] = {
    "name": "read_file",
    "description": "Read a UTF-8 source file from the repository workspace.",
    "input_schema": {
        "properties": {
            "end_line": {"description": "Inclusive end line.", "type": "integer"},
            "path": {"description": "Repo-relative file path.", "type": "string"},
            "start_line": {"description": "Inclusive start line.", "type": "integer"},
        },
        "required": ["path"],
        "type": "object",
    },
}

_TOOL_SEARCH_CANON: dict[str, Any] = {
    "name": "search_code",
    "description": "Run a ripgrep pattern search across repository source files.",
    "input_schema": {
        "properties": {
            "glob": {"description": "Optional filename glob filter.", "type": "string"},
            "pattern": {"description": "Regex or literal pattern.", "type": "string"},
        },
        "required": ["pattern"],
        "type": "object",
    },
}

_TOOL_TESTS_CANON: dict[str, Any] = {
    "name": "run_pytest",
    "description": "Execute targeted pytest modules in the isolated dev virtualenv.",
    "input_schema": {
        "properties": {
            "args": {
                "description": "Extra CLI flags for pytest.",
                "items": {"type": "string"},
                "type": "array",
            },
            "target": {"description": "Test file or node id.", "type": "string"},
        },
        "required": ["target"],
        "type": "object",
    },
    "cache_control": {"type": "ephemeral", "ttl": "5m"},
}

_TOOL_READ_DRIFT: dict[str, Any] = {
    "name": "read_file",
    "description": "Read a UTF-8 source file from the repository workspace.",
    "input_schema": {
        "type": "object",
        "required": ["path"],
        "properties": {
            "path": {"type": "string", "description": "Repo-relative file path."},
            "start_line": {"type": "integer", "description": "Inclusive start line."},
            "end_line": {"type": "integer", "description": "Inclusive end line."},
        },
    },
}

_TOOL_SEARCH_DRIFT: dict[str, Any] = {
    "name": "search_code",
    "description": "Run a ripgrep pattern search across repository source files.",
    "input_schema": {
        "type": "object",
        "required": ["pattern"],
        "properties": {
            "pattern": {"type": "string", "description": "Regex or literal pattern."},
            "glob": {"type": "string", "description": "Optional filename glob filter."},
        },
    },
}

_TOOL_TESTS_DRIFT: dict[str, Any] = {
    "name": "run_pytest",
    "description": "Execute targeted pytest modules in the isolated dev virtualenv.",
    "input_schema": {
        "type": "object",
        "required": ["target"],
        "properties": {
            "target": {"type": "string", "description": "Test file or node id."},
            "args": {
                "type": "array",
                "description": "Extra CLI flags for pytest.",
                "items": {"type": "string"},
            },
        },
    },
    "cache_control": {"type": "ephemeral", "ttl": "5m"},
}

_MSG_1 = {
    "role": "user",
    "content": "Audit retry backoff in billing/webhooks.py for duplicate invoice events.",
}
_MSG_2 = {
    "role": "assistant",
    "content": (
        "Checked billing/webhooks.py: the worker retries 429 and 5xx responses with jitter, "
        "but idempotency keys expire after 10 minutes while queue redelivery can arrive up to "
        "30 minutes later. Extending the dedupe TTL to 24h closes the duplicate window."
    ),
}
_MSG_3 = {"role": "user", "content": "Show the smallest patch plan and matching unit test cases."}
_MSG_4 = {
    "role": "assistant",
    "content": (
        "Update DEDUPE_TTL_SECONDS in billing/webhooks.py and add a late-redelivery test "
        "in tests/test_webhooks.py."
    ),
}
_MSG_5 = {"role": "user", "content": "Generate the patch diff and explain rollback safety."}
_MSG_6 = {
    "role": "assistant",
    "content": (
        "The TTL bump is additive and backward-compatible; rollback simply reverts "
        "the constant without schema changes."
    ),
}
_MSG_7 = {
    "role": "user",
    "content": "Spawn a parallel check for webhook signature tests.",
}
_MSG_8 = {
    "role": "user",
    "content": "Tests are green after my 7-minute break. Draft a concise PR description.",
}


def _make_demo_turn(
    seq: int,
    ts: str,
    *,
    system_text: str,
    tools: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    ttft_ms: float,
    prompt_tokens: int,
    cached_tokens: int,
    cache_creation_tokens: int,
    system_cache_control: bool = True,
) -> CapturedTurn:
    sys_block: dict[str, Any] = {"type": "text", "text": system_text}
    if system_cache_control:
        sys_block["cache_control"] = {"type": "ephemeral", "ttl": "5m"}
    body: dict[str, Any] = {
        "model": DEMO_MODEL,
        "max_tokens": 512,
        "stream": True,
        "system": [sys_block],
        "tools": tools,
        "messages": messages,
    }
    raw = json.dumps(body, sort_keys=False, separators=(",", ":"))
    norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/messages")
    return CapturedTurn(
        turn_id=f"demo-turn-{seq}",
        session_id=DEMO_SESSION_ID,
        seq_num=seq,
        timestamp_utc=ts,
        provider=ProviderFormat.ANTHROPIC_MESSAGES,
        endpoint="/v1/messages",
        model=DEMO_MODEL,
        ttft_ms=ttft_ms,
        total_latency_ms=ttft_ms + 320.0,
        status_code=200,
        streamed=True,
        request_raw_json=raw,
        normalized_payload=norm,
        telemetry=CacheTelemetry(
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            cache_creation_tokens=cache_creation_tokens,
            completion_tokens=140,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
        ),
    )


def build_demo_turns() -> tuple[str, list[CapturedTurn]]:
    """Return the synthetic 8-turn coding-agent trace showcasing all v1.0 diagnostics."""
    canon_tools = [_TOOL_READ_CANON, _TOOL_SEARCH_CANON, _TOOL_TESTS_CANON]
    drifted_tools = [_TOOL_TESTS_DRIFT, _TOOL_READ_DRIFT, _TOOL_SEARCH_DRIFT]
    turns = [
        # #1: Cold baseline
        _make_demo_turn(
            1,
            "2026-12-27T00:00:00.000Z",
            system_text=f"{_BASE_SYSTEM} Request timestamp: 2026-12-27T00:00:00Z",
            tools=canon_tools,
            messages=[_MSG_1],
            ttft_ms=1180.4,
            prompt_tokens=1240,
            cached_tokens=0,
            cache_creation_tokens=1200,
        ),
        # #2: Clean warm cache hit
        _make_demo_turn(
            2,
            "2026-12-27T00:00:25.000Z",
            system_text=f"{_BASE_SYSTEM} Request timestamp: 2026-12-27T00:00:00Z",
            tools=canon_tools,
            messages=[_MSG_1, _MSG_2, _MSG_3],
            ttft_ms=214.2,
            prompt_tokens=1330,
            cached_tokens=1232,
            cache_creation_tokens=80,
        ),
        # #3: Volatile timestamp injected into system prompt ($.system[0])
        _make_demo_turn(
            3,
            "2026-12-27T00:01:05.000Z",
            system_text=f"{_BASE_SYSTEM} Request timestamp: 2026-12-27T00:01:05Z",
            tools=canon_tools,
            messages=[_MSG_1, _MSG_2, _MSG_3, _MSG_4, _MSG_5],
            ttft_ms=1092.7,
            prompt_tokens=1410,
            cached_tokens=32,
            cache_creation_tokens=1340,
        ),
        # #4: MCP tools reordered + JSON schema keys reordered ($.tools[0]...)
        _make_demo_turn(
            4,
            "2026-12-27T00:01:40.000Z",
            system_text=f"{_BASE_SYSTEM} Request timestamp: 2026-12-27T00:01:05Z",
            tools=drifted_tools,
            messages=[_MSG_1, _MSG_2, _MSG_3, _MSG_4, _MSG_5],
            ttft_ms=1215.5,
            prompt_tokens=1410,
            cached_tokens=0,
            cache_creation_tokens=1392,
        ),
        # #5: Auxiliary title generator (system_prompt_swap)
        _make_demo_turn(
            5,
            "2026-12-27T00:01:55.000Z",
            system_text=(
                "Generate a 4-word sidebar title summarizing the user's coding task. "
                "Return plain text only."
            ),
            tools=[],
            messages=[{"role": "user", "content": "Audit retry backoff in billing/webhooks.py"}],
            ttft_ms=348.1,
            prompt_tokens=210,
            cached_tokens=0,
            cache_creation_tokens=0,
            system_cache_control=False,
        ),
        # #6: Return to main thread -> interleaved_request_eviction
        _make_demo_turn(
            6,
            "2026-12-27T00:02:20.000Z",
            system_text=f"{_BASE_SYSTEM} Request timestamp: 2026-12-27T00:01:05Z",
            tools=drifted_tools,
            messages=[_MSG_1, _MSG_2, _MSG_3, _MSG_4, _MSG_5, _MSG_6],
            ttft_ms=1164.3,
            prompt_tokens=1460,
            cached_tokens=0,
            cache_creation_tokens=1440,
        ),
        # #7: Parallel cold race (dispatched 350ms after #6 whose TTFT is 1164.3ms)
        _make_demo_turn(
            7,
            "2026-12-27T00:02:20.350Z",
            system_text=f"{_BASE_SYSTEM} Request timestamp: 2026-12-27T00:01:05Z",
            tools=drifted_tools,
            messages=[_MSG_1, _MSG_2, _MSG_3, _MSG_4, _MSG_5, _MSG_6, _MSG_7],
            ttft_ms=1198.2,
            prompt_tokens=1480,
            cached_tokens=0,
            cache_creation_tokens=1456,
        ),
        # #8: Idle pause 430s > 300s 5m TTL -> cache_ttl_expired (upgrade_1h)
        _make_demo_turn(
            8,
            "2026-12-27T00:09:30.350Z",
            system_text=f"{_BASE_SYSTEM} Request timestamp: 2026-12-27T00:01:05Z",
            tools=drifted_tools,
            messages=[_MSG_1, _MSG_2, _MSG_3, _MSG_4, _MSG_5, _MSG_6, _MSG_7, _MSG_8],
            ttft_ms=1208.9,
            prompt_tokens=1510,
            cached_tokens=0,
            cache_creation_tokens=1488,
        ),
    ]
    return DEMO_SESSION_ID, turns


def generate_demo_report(
    output_path: Path | str | None = None,
    *,
    block_size: int = 16,
) -> tuple[SessionAnalysis, SimulationReport, Path | None]:
    """Analyze the synthetic 8-turn demo trace and optionally write its HTML X-Ray."""
    session_id, turns = build_demo_turns()
    analysis = analyze_session(turns, session_id=session_id, block_size=block_size)
    simulation = simulate_what_if(turns, session_id=session_id, block_size=block_size)
    target: Path | None = None
    if output_path is not None:
        html = render_xray_html(analysis, simulation, turns)
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html, encoding="utf-8")
    return analysis, simulation, target


__all__ = ["DEMO_MODEL", "DEMO_SESSION_ID", "build_demo_turns", "generate_demo_report"]
