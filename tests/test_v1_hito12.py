"""Tests for Hito 12: toknix demo, smart CI gate, and surgical healer extensions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import toknix.cli.main as cli_main
from toknix.models import (
    CacheTelemetry,
    CapturedTurn,
    ProviderFormat,
    RootCauseCode,
    TokenCountMode,
    parse_request_payload,
)
from toknix.proxy import heal_request_body
from toknix.store import SessionStore

runner = CliRunner()


def test_cli_demo_offline_html_and_json_no_browser_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened_urls: list[str] = []
    monkeypatch.setattr(cli_main.webbrowser, "open", lambda url: opened_urls.append(url) or True)

    html_out = tmp_path / "demo.html"
    res = runner.invoke(cli_main.app, ["demo", "-o", str(html_out)])
    assert res.exit_code == 0
    assert html_out.exists()
    assert opened_urls == []  # Must NOT open browser without --open
    html_text = html_out.read_text(encoding="utf-8")
    for forbidden in ("http://", "https://", "<link ", "<script src="):
        assert forbidden not in html_text
    assert "parallel_cold_race" in html_text
    assert "json_path" in html_text

    res_json = runner.invoke(cli_main.app, ["demo", "-o", str(html_out), "--json"])
    assert res_json.exit_code == 0
    data = json.loads(res_json.output)
    assert data["analysis"]["turn_count"] == 8
    causes = {c for rep in data["analysis"]["turn_reports"] for c in rep["root_causes"]}
    assert RootCauseCode.PARALLEL_COLD_RACE.value in causes
    assert RootCauseCode.INTERLEAVED_REQUEST_EVICTION.value in causes
    assert RootCauseCode.CACHE_TTL_EXPIRED.value in causes
    assert RootCauseCode.SERVER_EVICTION_SUSPECTED.value not in causes

    # With --open, browser open IS called
    res_open = runner.invoke(cli_main.app, ["demo", "-o", str(html_out), "--open"])
    assert res_open.exit_code == 0
    assert len(opened_urls) == 1


def _write_turns(db_path: Path, items: list[dict[str, Any]]) -> None:
    with SessionStore(db_path) as store:
        for seq, payload in enumerate(items, start=1):
            raw = json.dumps(payload)
            norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/chat/completions")
            store.record_turn(
                CapturedTurn(
                    turn_id=f"g-{seq}",
                    session_id="gate-v1",
                    seq_num=seq,
                    timestamp_utc=f"2026-12-27T00:00:0{seq}+00:00",
                    provider=ProviderFormat.OPENAI_CHAT,
                    endpoint="/v1/chat/completions",
                    model="gpt-4o",
                    ttft_ms=10.0,
                    total_latency_ms=25.0,
                    status_code=200,
                    streamed=False,
                    request_raw_json=raw,
                    normalized_payload=norm,
                    telemetry=CacheTelemetry(
                        prompt_tokens=64,
                        cached_tokens=0,
                        token_count_mode=TokenCountMode.BACKEND_REPORTED,
                    ),
                )
            )


def test_cli_gate_exit_code_2_fail_on_break_and_ignore_compaction(tmp_path: Path) -> None:
    # Single turn -> insufficient data -> exit code 2
    one_turn_db = tmp_path / "one.sqlite"
    _write_turns(
        one_turn_db,
        [{"model": "gpt-4o", "messages": [{"role": "user", "content": "only one"}]}],
    )
    res_short = runner.invoke(cli_main.app, ["gate", str(one_turn_db)])
    assert res_short.exit_code == 2
    assert "Insufficient data" in res_short.output

    # History compaction shift only -> fails with --fail-on-break, passes with --ignore-compaction
    compact_db = tmp_path / "compact.sqlite"
    _write_turns(
        compact_db,
        [
            {
                "model": "gpt-4o",
                "messages": [
                    {"role": "system", "content": "Stable system"},
                    {"role": "user", "content": "first question"},
                    {"role": "assistant", "content": "first answer"},
                    {"role": "user", "content": "follow-up question"},
                ],
            },
            {
                "model": "gpt-4o",
                "messages": [
                    {"role": "system", "content": "Stable system"},
                    {"role": "user", "content": "follow-up question"},
                    {"role": "user", "content": "final question"},
                ],
            },
        ],
    )
    res_fail = runner.invoke(
        cli_main.app,
        ["gate", str(compact_db), "--min-prefix-reuse", "0.0", "--fail-on-break"],
    )
    assert res_fail.exit_code == 1
    assert "cache_breaks" in res_fail.output

    res_pass = runner.invoke(
        cli_main.app,
        [
            "gate",
            str(compact_db),
            "--min-prefix-reuse",
            "0.0",
            "--fail-on-break",
            "--ignore-compaction",
        ],
    )
    assert res_pass.exit_code == 0
    assert "GATE PASSED" in res_pass.output


def test_surgical_healer_volatile_system_and_pin_cache_key() -> None:
    anth_body = {
        "model": "claude-3-5-sonnet-20241022",
        "system": [
            {
                "type": "text",
                "text": "Policy line.\nCurrent time: 2026-12-27T01:02:03Z\nRequest-ID: req_abc\n",
            }
        ],
        "messages": [{"role": "user", "content": "hello"}],
    }
    raw_anth = json.dumps(anth_body).encode("utf-8")

    # Default --heal MUST NOT touch system prompt text
    res_default = heal_request_body(raw_anth, endpoint="/v1/messages")
    assert res_default.healed is False
    assert res_default.body == raw_anth

    # Opt-in heal_volatile_system stabilizes matching header lines only
    res_vol = heal_request_body(
        raw_anth,
        endpoint="/v1/messages",
        heal_volatile_system=True,
    )
    assert res_vol.healed is True
    assert "stabilized_volatile_system" in res_vol.actions
    out_anth = json.loads(res_vol.body.decode("utf-8"))
    assert "Policy line." in out_anth["system"][0]["text"]
    assert "<TIMESTAMP>" in out_anth["system"][0]["text"]
    assert "<ID>" in out_anth["system"][0]["text"]

    # Opt-in pin_cache_key injects/pins prompt_cache_key on OpenAI Chat/Responses (no tools needed)
    oai_body = {
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "hello"}],
        "prompt_cache_key": "ephemeral-random-123",
    }
    res_pin = heal_request_body(
        json.dumps(oai_body).encode("utf-8"),
        endpoint="/v1/chat/completions",
        pin_cache_key="stable-agent-lane",
    )
    assert res_pin.healed is True
    assert "pinned_cache_key" in res_pin.actions
    out_oai = json.loads(res_pin.body.decode("utf-8"))
    assert out_oai["prompt_cache_key"] == "stable-agent-lane"

    # Must NOT inject prompt_cache_key onto Anthropic endpoint
    res_no_pin = heal_request_body(
        raw_anth,
        endpoint="/v1/messages",
        pin_cache_key="stable-agent-lane",
    )
    assert res_no_pin.healed is False
    assert "pinned_cache_key" not in res_no_pin.actions
