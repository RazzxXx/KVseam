"""CLI tests for analyze, diff, simulate, and gate commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kvseam.cli.main import app as cli_app
from kvseam.models import (
    CacheTelemetry,
    CapturedTurn,
    ProviderFormat,
    TokenCountMode,
    parse_request_payload,
)
from kvseam.store import SessionStore

runner = CliRunner()


def _record_pair(db_path: Path, jsonl_path: Path, *, drift: bool) -> None:
    tool_a = {
        "type": "function",
        "function": {"name": "alpha", "description": "A", "parameters": {"type": "object"}},
    }
    tool_b = {
        "type": "function",
        "function": {"name": "beta", "description": "B", "parameters": {"type": "object"}},
    }
    sys_text = " ".join(f"policy_{i}" for i in range(30))
    sys_t1 = f"2026-12-27T00:00:01Z {sys_text}" if drift else sys_text
    sys_t2 = f"2026-12-27T01:02:03Z {sys_text}" if drift else sys_text
    req1 = {
        "model": "llama3.1:8b",
        "messages": [
            {"role": "system", "content": sys_t1},
            {"role": "user", "content": "q1"},
        ],
        "tools": [tool_a, tool_b],
    }
    req2 = {
        "model": "llama3.1:8b",
        "messages": [
            {"role": "system", "content": sys_t2},
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
        ],
        "tools": [tool_b, tool_a] if drift else [tool_a, tool_b],
    }
    with SessionStore(db_path) as store:
        for seq, req in ((1, req1), (2, req2)):
            raw = json.dumps(req)
            norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/chat/completions")
            store.record_turn(
                CapturedTurn(
                    turn_id=f"c-{seq}",
                    session_id="cli-sess",
                    seq_num=seq,
                    timestamp_utc=f"2026-12-27T00:00:0{seq}+00:00",
                    provider=ProviderFormat.OPENAI_CHAT,
                    endpoint="/v1/chat/completions",
                    model="llama3.1:8b",
                    ttft_ms=10.0 + seq * 5.0,
                    total_latency_ms=40.0,
                    status_code=200,
                    streamed=True,
                    request_raw_json=raw,
                    normalized_payload=norm,
                    telemetry=CacheTelemetry(
                        prompt_tokens=64,
                        cached_tokens=0 if drift else 48,
                        completion_tokens=8,
                        token_count_mode=TokenCountMode.BACKEND_REPORTED,
                    ),
                )
            )
        store.export_jsonl(jsonl_path, session_id="cli-sess")


def test_cli_analyze_diff_simulate_and_gate_fail(tmp_path: Path) -> None:
    db_file = tmp_path / "drift.sqlite"
    jsonl_file = tmp_path / "drift.jsonl"
    _record_pair(db_file, jsonl_file, drift=True)

    res_analyze = runner.invoke(cli_app, ["analyze", str(db_file), "--block-size", "16"])
    assert res_analyze.exit_code == 0
    assert "Root-Cause Ranking" in res_analyze.output
    assert "volatile_system_field" in res_analyze.output
    assert "tool_order_drift" in res_analyze.output

    res_analyze_json = runner.invoke(cli_app, ["analyze", str(jsonl_file), "--json"])
    assert res_analyze_json.exit_code == 0
    data = json.loads(res_analyze_json.output)
    assert data["session_id"] == "cli-sess"
    assert data["turn_count"] == 2

    res_diff = runner.invoke(cli_app, ["diff", str(db_file), "1", "2", "--block-size", "16"])
    assert res_diff.exit_code == 0
    assert "Before:" in res_diff.output
    assert "After:" in res_diff.output

    res_sim = runner.invoke(
        cli_app,
        ["simulate", str(db_file), "--input-price", "3.0", "--ttl-seconds", "300", "--json"],
    )
    assert res_sim.exit_code == 0
    sim_data = json.loads(res_sim.output)
    assert sim_data["tokens_rescued"] > 0
    assert sim_data["est_savings_usd"] is not None
    assert sim_data["est_savings_usd"] > 0

    res_gate = runner.invoke(
        cli_app,
        ["gate", str(db_file), "--min-prefix-reuse", "0.85", "--max-tool-drift", "0"],
    )
    assert res_gate.exit_code == 1
    assert "GATE FAILED" in res_gate.output


def test_cli_gate_pass_on_stable_session(tmp_path: Path) -> None:
    db_file = tmp_path / "stable.sqlite"
    jsonl_file = tmp_path / "stable.jsonl"
    _record_pair(db_file, jsonl_file, drift=False)

    res_gate = runner.invoke(
        cli_app,
        ["gate", str(jsonl_file), "--min-prefix-reuse", "0.80", "--max-tool-drift", "0"],
    )
    assert res_gate.exit_code == 0
    assert "GATE PASSED" in res_gate.output


def test_cli_gate_github_summary_and_markdown_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "drift_ci.sqlite"
    jsonl_file = tmp_path / "drift_ci.jsonl"
    summary_file = tmp_path / "gh_summary.md"
    md_out = tmp_path / "gate_report.md"
    _record_pair(db_file, jsonl_file, drift=True)

    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    res = runner.invoke(
        cli_app,
        [
            "gate",
            str(db_file),
            "--min-prefix-reuse",
            "0.85",
            "--max-tool-drift",
            "0",
            "--github-summary",
            "--markdown-out",
            str(md_out),
        ],
    )
    assert res.exit_code == 1
    assert summary_file.exists()
    assert md_out.exists()
    summary_md = summary_file.read_text(encoding="utf-8")
    assert "## KVSeam KV-Cache Gate: FAIL" in summary_md
    assert "What-If Rescued" in summary_md
    assert "volatile_system_field" in summary_md

    # When GITHUB_STEP_SUMMARY is absent, gate warns cleanly without crashing
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    res_no_env = runner.invoke(
        cli_app,
        ["gate", str(db_file), "--min-prefix-reuse", "0.0", "--github-summary"],
    )
    assert res_no_env.exit_code == 0
    assert "GITHUB_STEP_SUMMARY is not set" in res_no_env.output
