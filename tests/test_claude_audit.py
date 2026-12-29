"""Tests for offline Claude Code JSONL transcript auditor (``kvseam audit-claude``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from kvseam.analyzer import audit_claude_transcripts, discover_claude_transcripts
from kvseam.cli.main import app as cli_app

runner = CliRunner()


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r) for r in rows) + "\n"
    path.write_text(text, encoding="utf-8")


def test_claude_audit_covers_all_four_real_world_traps(tmp_path: Path) -> None:
    projects = tmp_path / "projects" / "my-repo"
    main_file = projects / "session-main.jsonl"
    sub_file = projects / "session-main" / "subagents" / "agent-abc.jsonl"

    # Trap 1 & 2: 3 streaming chunks sharing requestId (distinct uuids!) MUST count ONCE,
    # keeping the final chunk with non-null stop_reason / highest output_tokens.
    _write_jsonl(
        main_file,
        [
            {
                "uuid": "u-chunk-1",
                "requestId": "req_001",
                "sessionId": "session-main",
                "isSidechain": False,
                "timestamp": "2026-12-27T00:00:00Z",
                "message": {
                    "id": "msg_001",
                    "model": "claude-sonnet-4-20250514",
                    "stop_reason": None,
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 12,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 1000,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 600,
                            "ephemeral_1h_input_tokens": 400,
                        },
                    },
                },
            },
            {
                "uuid": "u-chunk-2",
                "requestId": "req_001",
                "sessionId": "session-main",
                "isSidechain": False,
                "timestamp": "2026-12-27T00:00:01Z",
                "message": {
                    "id": "msg_001",
                    "model": "claude-sonnet-4-20250514",
                    "stop_reason": None,
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 55,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 1000,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 600,
                            "ephemeral_1h_input_tokens": 400,
                        },
                    },
                },
            },
            {
                "uuid": "u-chunk-3",
                "requestId": "req_001",
                "sessionId": "session-main",
                "isSidechain": False,
                "timestamp": "2026-12-27T00:00:02Z",
                "message": {
                    "id": "msg_001",
                    "model": "claude-sonnet-4-20250514",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 90,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 1000,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 600,
                            "ephemeral_1h_input_tokens": 400,
                        },
                    },
                },
            },
            # Fallback dedup by message.id when requestId is absent + >5m gap + MODEL_SWITCH
            {
                "uuid": "u-chunk-4",
                "sessionId": "session-main",
                "isSidechain": False,
                "timestamp": "2026-12-27T00:07:00Z",
                "message": {
                    "id": "msg_002",
                    "model": "claude-opus-4-20250514",
                    "stop_reason": None,
                    "usage": {
                        "input_tokens": 50,
                        "output_tokens": 10,
                        "cache_read_input_tokens": 200,
                        "cache_creation_input_tokens": 800,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 800,
                            "ephemeral_1h_input_tokens": 0,
                        },
                    },
                },
            },
            {
                "uuid": "u-chunk-5",
                "sessionId": "session-main",
                "isSidechain": False,
                "timestamp": "2026-12-27T00:07:01Z",
                "message": {
                    "id": "msg_002",
                    "model": "claude-opus-4-20250514",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 50,
                        "output_tokens": 40,
                        "cache_read_input_tokens": 200,
                        "cache_creation_input_tokens": 800,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 800,
                            "ephemeral_1h_input_tokens": 0,
                        },
                    },
                },
            },
            # Trap 3: Inline sidechain event inside main file MUST land in subagents lane
            {
                "uuid": "u-side-1",
                "requestId": "req_side_inline",
                "sessionId": "session-main",
                "isSidechain": True,
                "timestamp": "2026-12-27T00:08:00Z",
                "message": {
                    "id": "msg_side_1",
                    "model": "claude-sonnet-4-20250514",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 15,
                        "cache_read_input_tokens": 500,
                        "cache_creation_input_tokens": 0,
                    },
                },
            },
        ],
    )

    # Subagent transcript stored under nested subagents/ directory (Trap 1 + 3)
    _write_jsonl(
        sub_file,
        [
            {
                "uuid": "u-sub-1",
                "requestId": "req_sub_dir",
                "sessionId": "agent-abc",
                "isSidechain": False,
                "timestamp": "2026-12-27T00:09:00Z",
                "message": {
                    "id": "msg_sub_1",
                    "model": "claude-3-5-haiku-20241022",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 40,
                        "output_tokens": 25,
                        "cache_read_input_tokens": 300,
                        "cache_creation_input_tokens": 100,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 0,
                            "ephemeral_1h_input_tokens": 100,
                        },
                    },
                },
            }
        ],
    )

    discovered = discover_claude_transcripts(tmp_path)
    assert len(discovered) == 2
    assert any("subagents" in p.parts for p in discovered)

    report = audit_claude_transcripts(tmp_path)
    assert report.files_scanned == 2
    assert report.raw_events_seen == 7
    assert report.deduplicated_turns == 4  # 2 main + 1 inline sidechain + 1 subagents/ file

    # Main lane: 2 deduplicated turns (NO 3x inflation!)
    assert report.main.turn_count == 2
    assert report.main.input_tokens == 150
    assert report.main.output_tokens == 130  # 90 + 40
    assert report.main.cache_read_tokens == 200
    assert report.main.cache_write_5m_tokens == 1400  # 600 + 800
    assert report.main.cache_write_1h_tokens == 400
    assert report.main.gaps_over_5m == 1
    assert report.main.ttl_gap_drops == 1
    assert report.main.model_switches == 1
    assert report.main.est_input_cache_cost_usd is not None
    # Verify exact 5-token math:
    # Turn 1 (sonnet $3/MTok): 100*3 + 600*3*1.25 + 400*3*2.0 = 300 + 2250 + 2400 = 4950 / 1e6
    # Turn 2 (opus $15/MTok): 50*15 + 200*15*0.1 + 800*15*1.25 = 750 + 300 + 15000 = 16050 / 1e6
    assert abs(report.main.est_input_cache_cost_usd - 0.021) < 1e-6

    # Subagents lane: inline isSidechain + nested subagents/ file
    assert report.subagents.turn_count == 2
    assert report.subagents.cache_read_tokens == 800
    assert report.subagents.cache_write_1h_tokens == 100

    # CLI JSON & Rich rendering
    res_json = runner.invoke(cli_app, ["audit-claude", str(tmp_path), "--json"])
    assert res_json.exit_code == 0
    payload = json.loads(res_json.output)
    assert payload["deduplicated_turns"] == 4
    assert payload["main"]["cache_write_5m_tokens"] == 1400
    assert payload["main"]["cache_write_1h_tokens"] == 400

    res_rich = runner.invoke(cli_app, ["audit-claude", str(tmp_path), "--top", "5"])
    assert res_rich.exit_code == 0
    assert "Lane Breakdown" in res_rich.output
    assert "main" in res_rich.output
    assert "subagents" in res_rich.output


def test_claude_audit_missing_model_unpriced_and_streaming_bad_utf8(tmp_path: Path) -> None:
    transcript = tmp_path / "missing_model.jsonl"
    valid_line = (
        json.dumps(
            {
                "requestId": "req_nomodel",
                "sessionId": "s-nomodel",
                "timestamp": "2026-12-27T00:00:00Z",
                "message": {
                    "id": "m1",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 500,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 100,
                        "cache_creation_input_tokens": 200,
                    },
                },
            }
        ).encode("utf-8")
        + b"\n"
    )
    bad_utf8_line = b'{"broken": "\xff\xfe"}\n'
    transcript.write_bytes(bad_utf8_line + valid_line)

    report = audit_claude_transcripts(transcript)
    assert report.files_scanned == 1
    assert report.deduplicated_turns == 1
    assert report.main.unpriced_turns == 1
    assert report.main.est_input_cache_cost_usd is None

    res = runner.invoke(cli_app, ["audit-claude", str(transcript)])
    assert res.exit_code == 0
    assert "Unpriced Turns:" in res.output
