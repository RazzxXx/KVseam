"""Tests for the self-contained interactive HTML KV-Block X-Ray report."""

from __future__ import annotations

import json
import re
from pathlib import Path

from typer.testing import CliRunner

from kvseam.analyzer import analyze_session, simulate_what_if
from kvseam.cli.main import app as cli_app
from kvseam.models import (
    CacheTelemetry,
    CapturedTurn,
    ProviderFormat,
    TokenCountMode,
    parse_request_payload,
)
from kvseam.report import render_xray_html
from kvseam.store import SessionStore

runner = CliRunner()


def _xss_turns() -> list[CapturedTurn]:
    payload1 = {
        "model": "llama3.1:8b",
        "messages": [
            {
                "role": "system",
                "content": (
                    'ts=2026-12-27T00:00:01Z <script>alert("xss")</script> '
                    + " ".join(f"rule_{i}" for i in range(24))
                ),
            },
            {"role": "user", "content": "</script><img src=x onerror=alert(1)>"},
        ],
    }
    payload2 = {
        "model": "llama3.1:8b",
        "messages": [
            {
                "role": "system",
                "content": (
                    'ts=2026-12-27T00:01:02Z <script>alert("xss")</script> '
                    + " ".join(f"rule_{i}" for i in range(24))
                ),
            },
            {"role": "user", "content": "</script><img src=x onerror=alert(1)>"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "next"},
        ],
    }
    turns: list[CapturedTurn] = []
    for seq, obj in ((1, payload1), (2, payload2)):
        raw = json.dumps(obj)
        norm = parse_request_payload(raw.encode("utf-8"), endpoint="/api/chat")
        turns.append(
            CapturedTurn(
                turn_id=f"rep-{seq}",
                session_id="rep-sess",
                seq_num=seq,
                timestamp_utc=f"2026-12-27T00:00:0{seq}+00:00",
                provider=ProviderFormat.OLLAMA_CHAT,
                endpoint="/api/chat",
                model="llama3.1:8b",
                ttft_ms=10.0 + seq * 3.0,
                total_latency_ms=40.0,
                status_code=200,
                streamed=False,
                request_raw_json=raw,
                normalized_payload=norm,
                telemetry=CacheTelemetry(
                    prompt_tokens=64,
                    cached_tokens=0,
                    completion_tokens=4,
                    token_count_mode=TokenCountMode.BACKEND_REPORTED,
                ),
            )
        )
    return turns


def test_html_report_self_contained_xss_safe_and_complete() -> None:
    turns = _xss_turns()
    analysis = analyze_session(turns, session_id="rep-sess", block_size=16)
    simulation = simulate_what_if(turns, session_id="rep-sess", block_size=16)
    html = render_xray_html(analysis, simulation, turns)

    # Zero external CDN links or asset fetches
    assert "http://" not in html
    assert "https://" not in html
    assert "<link " not in html.lower()
    assert not re.search(r"<script[^>]+src=", html, flags=re.IGNORECASE)

    # XSS safety: raw script tags must be escaped inside the embedded JSON
    match = re.search(
        r'<script id="kvseam-data" type="application/json">(.*?)</script>',
        html,
        flags=re.DOTALL,
    )
    assert match is not None
    embedded_raw = match.group(1)
    assert "<script>" not in embedded_raw
    assert "</script>" not in embedded_raw
    assert "\\u003cscript\\u003e" in embedded_raw
    assert ".innerHTML" not in html

    # Embedded payload parses cleanly and contains heatmap + What-If + estimation banner
    data = json.loads(embedded_raw)
    assert data["analysis"]["is_estimated"] is True
    assert len(data["turns"]) == 2
    assert data["simulation"]["tokens_rescued"] > 0
    assert "ESTIMATED_CHAR_HEURISTIC" in html
    assert "Est. Cost & TTL Impact (5m vs 1h)" in html
    assert "Local inference ($0 API cost" in html
    assert "evicted=" in html
    assert "Theoretical Prefix Overlap" in html
    assert "Backend Cache Hit Rate" in html
    assert "tiktoken (canonical prefix)" in html
    assert "exact tokenizer" not in html


def test_cli_report_command(tmp_path: Path) -> None:
    db_file = tmp_path / "report.sqlite"
    out_html = tmp_path / "out" / "xray.html"
    with SessionStore(db_file) as store:
        for turn in _xss_turns():
            store.record_turn(turn)

    result = runner.invoke(
        cli_app,
        ["report", str(db_file), "-o", str(out_html), "--block-size", "16"],
    )
    assert result.exit_code == 0
    assert out_html.exists()
    normalized = " ".join(result.output.split())
    assert "0 external assets" in normalized
    content = out_html.read_text(encoding="utf-8")
    assert content.startswith("<!doctype html>")
