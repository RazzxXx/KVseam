"""Tests for ``--redact`` raw-byte privacy, Rich live dashboard, and ``kvseam watch``."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from mock_upstream import create_mock_upstream
from rich.console import Console
from typer.testing import CliRunner

import kvseam.cli.main as cli_main
import kvseam.proxy.app as proxy_app_mod
from kvseam.analyzer import analyze_session, diff_turns, simulate_what_if
from kvseam.models import (
    CacheTelemetry,
    CapturedTurn,
    NormalizedPayload,
    ProviderFormat,
    RootCauseCode,
    TokenCountMode,
    parse_request_payload,
    redact_normalized_payload,
)
from kvseam.proxy import ProxyConfig, create_proxy_app
from kvseam.report import render_live_dashboard, sanitize_terminal_text, write_xray_report
from kvseam.store import SessionStore, load_jsonl, read_turns_readonly

runner = CliRunner()


def _openai_req(
    *,
    system_text: str,
    tools: list[dict[str, Any]],
    user_text: str,
    user_name: str = "SECRET_USER_NAME_ZETA",
) -> dict[str, Any]:
    return {
        "model": "gpt-4o",
        "stream": False,
        "prompt_cache_key": "tenant-secret-cache-key-777",
        "tools": tools,
        "messages": [
            {"role": "system", "content": system_text},
            {"role": "user", "name": user_name, "content": user_text},
            {
                "role": "tool",
                "tool_call_id": "SECRET_CALL_ID_EPSILON",
                "name": "alpha_tool",
                "content": "SECRET_TOOL_RESULT_OMEGA",
            },
        ],
    }


def _tool_def(name: str, description: str, prop: str) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {prop: {"type": "string"}},
            },
        },
    }


@pytest.mark.asyncio
async def test_proxy_redact_strips_plaintext_from_disk_and_keeps_forensics(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "redacted.sqlite"
    jsonl_path = tmp_path / "redacted.jsonl"
    html_path = tmp_path / "redacted.html"
    md_path = tmp_path / "redacted.md"

    upstream_app, _ = create_mock_upstream(block_size=16)
    upstream_transport = httpx.ASGITransport(app=upstream_app)
    store = SessionStore(db_path)
    config = ProxyConfig(
        upstream_url="http://mock-upstream",
        db_path=db_path,
        session_id="redact-sess",
        redact=True,
    )
    proxy_app = create_proxy_app(config, store=store, transport=upstream_transport)

    tool_a = _tool_def("alpha_tool", "SECRET_TOOL_DESC_ALPHA", "secret_schema_prop_gamma")
    tool_b = _tool_def("beta_tool", "SECRET_TOOL_DESC_BETA", "secret_schema_prop_delta")

    base_sys = "TOP_SECRET_SYS_POLICY_ALPHA " + ("guidance " * 30)
    reqs = [
        _openai_req(
            system_text=f"{base_sys} ts=2026-12-27T00:00:01Z",
            tools=[tool_a, tool_b],
            user_text="SECRET_USER_PROMPT_TURN_ONE",
        ),
        _openai_req(
            system_text=f"{base_sys} ts=2026-12-27T00:05:01Z",
            tools=[tool_a, tool_b],
            user_text="SECRET_USER_PROMPT_TURN_TWO",
        ),
        _openai_req(
            system_text=f"{base_sys} ts=2026-12-27T00:05:01Z",
            tools=[tool_b, tool_a],
            user_text="SECRET_USER_PROMPT_TURN_THREE",
        ),
    ]

    headers = {
        "Authorization": "Bearer SECRET_BEARER_TOKEN_XYZ",
        "x-api-key": "SECRET_API_KEY_XYZ",
        "x-goog-api-key": "SECRET_GOOG_KEY_XYZ",
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app),
        base_url="http://kvseam-proxy",
    ) as client:
        for payload in reqs:
            resp = await client.post(
                "/v1/chat/completions?key=SECRET_QUERY_KEY_XYZ",
                json=payload,
                headers=headers,
            )
            assert resp.status_code == 200

    store.export_jsonl(jsonl_path, session_id="redact-sess")

    # Inspect raw bytes on SQLite DB, WAL sidecar (if present), and JSONL export.
    secrets = [
        b"SECRET_BEARER_TOKEN_XYZ",
        b"SECRET_API_KEY_XYZ",
        b"SECRET_GOOG_KEY_XYZ",
        b"SECRET_QUERY_KEY_XYZ",
        b"tenant-secret-cache-key-777",
        b"TOP_SECRET_SYS_POLICY_ALPHA",
        b"SECRET_TOOL_DESC_ALPHA",
        b"SECRET_TOOL_DESC_BETA",
        b"secret_schema_prop_gamma",
        b"secret_schema_prop_delta",
        b"SECRET_USER_PROMPT_TURN_ONE",
        b"SECRET_USER_PROMPT_TURN_TWO",
        b"SECRET_USER_PROMPT_TURN_THREE",
        b"SECRET_USER_NAME_ZETA",
        b"SECRET_CALL_ID_EPSILON",
        b"SECRET_TOOL_RESULT_OMEGA",
    ]

    wal_path = Path(f"{db_path}-wal")
    candidate_files = [db_path, jsonl_path]
    if wal_path.exists():
        candidate_files.append(wal_path)

    for file_path in candidate_files:
        raw_bytes = file_path.read_bytes()
        for secret in secrets:
            assert secret not in raw_bytes, f"Leaked {secret!r} in {file_path}"

    # Verify decoded raw_prefix_b64 also contains zero plaintext secrets.
    loaded_turns = load_jsonl(jsonl_path)
    assert len(loaded_turns) == 3
    for turn in loaded_turns:
        assert turn.redacted is True
        raw_req = json.loads(turn.request_raw_json)
        assert raw_req["redacted"] is True
        assert turn.normalized_payload is not None
        b64 = turn.normalized_payload.to_dict()["raw_prefix_b64"]
        decoded_prefix = base64.b64decode(b64.encode("ascii"))
        for secret in secrets:
            assert secret not in decoded_prefix

    store.close()

    # Forensics must continue working cleanly over redacted DB.
    analysis = analyze_session(loaded_turns, session_id="redact-sess")
    assert analysis.redacted_turns == 3
    report_t2 = analysis.turn_reports[0]
    report_t3 = analysis.turn_reports[1]
    assert RootCauseCode.VOLATILE_SYSTEM_FIELD in report_t2.root_causes
    assert RootCauseCode.TOOL_ORDER_DRIFT in report_t3.root_causes

    diff_rep = diff_turns(loaded_turns[0], loaded_turns[1])
    assert diff_rep.diff_snippet_before == (
        "[REDACTED — plaintext stripped, hashes & block metrics preserved]"
    )
    assert diff_rep.diff_snippet_after == (
        "[REDACTED — plaintext stripped, hashes & block metrics preserved]"
    )

    sim = simulate_what_if(loaded_turns, session_id="redact-sess")
    assert sim.session_id == "redact-sess"

    res_analyze = runner.invoke(cli_main.app, ["analyze", str(db_path)])
    assert res_analyze.exit_code == 0
    assert "volatile_system_field" in res_analyze.output

    res_diff = runner.invoke(cli_main.app, ["diff", str(db_path), "1", "2"])
    assert res_diff.exit_code == 0
    assert "REDACTED" in res_diff.output

    res_gate = runner.invoke(
        cli_main.app,
        ["gate", str(db_path), "--min-prefix-reuse", "0.0", "--markdown-out", str(md_path)],
    )
    assert res_gate.exit_code == 0
    assert md_path.exists()

    write_xray_report(db_path, html_path)
    html_text = html_path.read_text(encoding="utf-8")
    assert "Privacy mode (--redact)" in html_text
    assert "redacted" in html_text
    for secret in secrets:
        assert secret.decode("ascii") not in html_text


@pytest.mark.asyncio
async def test_proxy_redact_fails_closed_on_redaction_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "fail_closed.sqlite"
    upstream_app, _ = create_mock_upstream(block_size=16)
    store = SessionStore(db_path)
    config = ProxyConfig(
        upstream_url="http://mock-upstream",
        db_path=db_path,
        session_id="fc-sess",
        redact=True,
    )
    proxy_app = create_proxy_app(
        config,
        store=store,
        transport=httpx.ASGITransport(app=upstream_app),
    )

    def _boom(_payload: Any) -> Any:
        raise RuntimeError("boom-secret-prompt")

    monkeypatch.setattr(proxy_app_mod, "redact_normalized_payload", _boom)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app),
        base_url="http://kvseam-proxy",
    ) as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "ULTRA_PRIVATE_USER_TEXT"}],
            },
        )
        assert resp.status_code == 200

    turns = store.list_turns("fc-sess")
    store.close()
    assert len(turns) == 1
    assert turns[0].redacted is True
    assert turns[0].normalized_payload is None
    assert turns[0].proxy_error == "redact_failed:RuntimeError"
    assert json.loads(turns[0].request_raw_json) == {
        "model": "gpt-4o",
        "provider": "openai_chat",
        "redacted": True,
    }
    raw_db = db_path.read_bytes()
    assert b"ULTRA_PRIVATE_USER_TEXT" not in raw_db
    assert b"boom-secret-prompt" not in raw_db


def test_redacted_interleaved_request_eviction() -> None:
    def _make_turn(seq: int, system_text: str, user_text: str, cached: int) -> CapturedTurn:
        raw = json.dumps(
            {
                "model": "gpt-4o",
                "messages": [
                    {"role": "system", "content": system_text},
                    {"role": "user", "content": user_text},
                ],
            }
        )
        norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/chat/completions")
        redacted_norm = redact_normalized_payload(norm)
        return CapturedTurn(
            turn_id=f"r-{seq}",
            session_id="interleaved",
            seq_num=seq,
            timestamp_utc=f"2026-12-27T00:00:{seq:02d}+00:00",
            provider=ProviderFormat.OPENAI_CHAT,
            endpoint="/v1/chat/completions",
            model="gpt-4o",
            ttft_ms=10.0,
            total_latency_ms=20.0,
            status_code=200,
            streamed=False,
            request_raw_json='{"redacted":true}',
            normalized_payload=redacted_norm,
            telemetry=CacheTelemetry(
                prompt_tokens=128,
                cached_tokens=cached,
                token_count_mode=TokenCountMode.BACKEND_REPORTED,
            ),
            redacted=True,
        )

    main_sys = "Main coding agent instructions " * 10
    turns = [
        _make_turn(1, f"{main_sys} ts=2026-12-27T00:00:01Z", "task", cached=0),
        _make_turn(2, "Short title generator prompt", "summarize", cached=0),
        _make_turn(3, f"{main_sys} ts=2026-12-27T00:00:03Z", "task", cached=0),
    ]
    analysis = analyze_session(turns, session_id="interleaved")
    assert analysis.turn_reports[0].root_causes == (RootCauseCode.SYSTEM_PROMPT_SWAP,)
    assert RootCauseCode.INTERLEAVED_REQUEST_EVICTION in analysis.turn_reports[1].root_causes


def test_render_live_dashboard_empty_and_populated() -> None:
    console_empty = Console(width=120, record=True)
    console_empty.print(
        render_live_dashboard(
            (),
            session_id="live-empty",
            target_label="session.sqlite",
            heal=True,
            redact=True,
        )
    )
    empty_out = console_empty.export_text()
    assert "kvseam live dashboard" in empty_out
    assert "waiting for traffic..." in empty_out
    assert "HEAL" in empty_out
    assert "REDACT" in empty_out

    def _turn(seq: int, ts: str, cached: int, *, model: str, provider: ProviderFormat) -> Any:
        raw = json.dumps(
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": f"Policy rules ts={ts}"},
                    {"role": "user", "content": "hello"},
                ],
            }
        )
        ep = "/api/chat" if provider is ProviderFormat.OLLAMA_CHAT else "/v1/chat/completions"
        norm = parse_request_payload(raw.encode("utf-8"), endpoint=ep)
        return CapturedTurn(
            turn_id=f"lt-{seq}",
            session_id="live-pop",
            seq_num=seq,
            timestamp_utc=f"2026-12-27T00:00:{seq:02d}+00:00",
            provider=provider,
            endpoint=ep,
            model=model,
            ttft_ms=12.5 + seq,
            total_latency_ms=25.0 + seq,
            status_code=200,
            streamed=True,
            request_raw_json=raw,
            normalized_payload=norm,
            telemetry=CacheTelemetry(
                prompt_tokens=64,
                cached_tokens=cached,
                token_count_mode=TokenCountMode.BACKEND_REPORTED,
            ),
            healed=(seq == 2),
            redacted=(seq == 2),
            proxy_error=("warn" if seq == 2 else None),
        )

    local_turns = [
        _turn(
            1, "2026-12-27T00:00:01Z", 0, model="qwen2.5:3b", provider=ProviderFormat.OLLAMA_CHAT
        ),
        _turn(
            2,
            "2026-12-27T00:05:01Z",
            16,
            model="qwen2.5:3b",
            provider=ProviderFormat.OLLAMA_CHAT,
        ),
    ]
    console_local = Console(width=120, record=True)
    console_local.print(
        render_live_dashboard(local_turns, session_id="live-pop", target_label="ollama")
    )
    local_out = console_local.export_text()
    assert "Local / $0" in local_out
    assert "volatile_system_field" in local_out
    assert "[healed]" in local_out
    assert "[redacted]" in local_out
    assert "[fail-open]" in local_out

    console_cloud = Console(width=120, record=True)
    console_cloud.print(
        render_live_dashboard(
            local_turns,
            session_id="live-pop",
            target_label="cloud",
            input_price_per_mtok=3.0,
        )
    )
    assert "est. $" in console_cloud.export_text()


def test_cli_watch_once_and_non_tty_live_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_db = tmp_path / "missing.sqlite"
    res_missing = runner.invoke(cli_main.app, ["watch", str(missing_db), "--once"])
    assert res_missing.exit_code == 0
    assert "waiting for traffic..." in res_missing.output

    db_path = tmp_path / "watch.sqlite"
    with SessionStore(db_path) as store:
        for seq, ts in [(1, "2026-12-27T00:00:01Z"), (2, "2026-12-27T00:05:01Z")]:
            raw = json.dumps(
                {
                    "model": "gpt-4o",
                    "messages": [
                        {"role": "system", "content": f"Base policy {ts}"},
                        {"role": "user", "content": "ping"},
                    ],
                }
            )
            norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/chat/completions")
            store.record_turn(
                CapturedTurn(
                    turn_id=f"w-{seq}",
                    session_id="watch-sess",
                    seq_num=seq,
                    timestamp_utc=f"2026-12-27T00:00:{seq:02d}+00:00",
                    provider=ProviderFormat.OPENAI_CHAT,
                    endpoint="/v1/chat/completions",
                    model="gpt-4o",
                    ttft_ms=10.0,
                    total_latency_ms=20.0,
                    status_code=200,
                    streamed=False,
                    request_raw_json=raw,
                    normalized_payload=norm,
                    telemetry=CacheTelemetry(
                        prompt_tokens=32,
                        cached_tokens=0,
                        token_count_mode=TokenCountMode.BACKEND_REPORTED,
                    ),
                )
            )

    res_watch = runner.invoke(cli_main.app, ["watch", str(db_path), "--once"])
    assert res_watch.exit_code == 0
    assert "kvseam live dashboard" in res_watch.output
    assert "Live KPIs" in res_watch.output
    assert "volatile_system_field" in res_watch.output

    # Verify CLI help exposes --redact and --live
    proxy_help = runner.invoke(cli_main.app, ["proxy", "--help"])
    assert proxy_help.exit_code == 0
    proxy_help_text = re.sub(r"\x1b\[[0-9;]*m", "", proxy_help.output)
    assert "--redact" in proxy_help_text
    assert "--live" in proxy_help_text

    wrap_help = runner.invoke(cli_main.app, ["wrap", "--help"])
    assert wrap_help.exit_code == 0
    wrap_help_text = re.sub(r"\x1b\[[0-9;]*m", "", wrap_help.output)
    assert "--redact" in wrap_help_text

    # Verify non-TTY fallback on `kvseam proxy --live`
    ran_server = False

    def _fake_uvicorn_run(*_args: Any, **_kwargs: Any) -> None:
        nonlocal ran_server
        ran_server = True

    monkeypatch.setattr(cli_main.uvicorn, "run", _fake_uvicorn_run)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    res_live_fallback = runner.invoke(
        cli_main.app,
        ["proxy", "--upstream", "http://127.0.0.1:9", "--live", "--db", str(tmp_path / "p.sqlite")],
    )
    assert res_live_fallback.exit_code == 0
    assert ran_server is True
    assert "falling back to line logs" in res_live_fallback.output


def test_sanitize_terminal_text_and_live_dashboard_escaping() -> None:
    raw = (
        "line1\r\n"
        "\x1b[31mRED\x1b[0m\t"
        "\x9b1mC1\x9b0m "
        "\x1b]8;;https://evil.test\x07click\x1b]8;;\x1b\\ "
        "\x9d0;title\x07 "
        "\x1bPdcs\x1b\\ "
        "\x1b_apc\x1b\\ "
        "\x1b^pm\x1b\\ "
        "fake\rspoof\x00\x07\x7f"
    )
    cleaned = sanitize_terminal_text(raw)
    assert cleaned == "line1\nRED\tC1 click     fakespoof"

    evil_model = "\x1b]52;c;ZGF0YQ==\x07\x1b[31m[bold red]evil[/bold red]\rspoof"
    evil_session = "sess-\x1b[32m[red]boom[/red]\r\n"
    evil_target = "http://mock\x1b]0;t\x07[underline]x[/underline]"
    turn = CapturedTurn(
        turn_id="t-esc",
        session_id=evil_session,
        seq_num=1,
        timestamp_utc="2026-12-27T00:00:01+00:00",
        provider=ProviderFormat.OPENAI_CHAT,
        endpoint="/v1/chat/completions",
        model=evil_model,
        ttft_ms=5.0,
        total_latency_ms=10.0,
        status_code=200,
        streamed=True,
        request_raw_json="{}",
        normalized_payload=None,
        telemetry=CacheTelemetry(
            prompt_tokens=10,
            cached_tokens=0,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
        ),
        proxy_error="err-\x1b[31m[bold]x[/bold]\rbad",
    )
    console = Console(width=140, record=True)
    console.print(
        render_live_dashboard(
            [turn],
            session_id=evil_session,
            target_label=evil_target,
        )
    )
    out = console.export_text()
    for ctrl in ("\x1b", "\x9b", "\x9d", "\x07", "\r"):
        assert ctrl not in out
    # Rich Text cells must preserve bracket text WITHOUT literal backslashes.
    assert "[bold red]evil[/bold red]" in out
    assert "\\[bold red]" not in out
    assert "[red]boom[/red]" in out
    assert "[underline]x[/underline]" in out


def test_watch_readonly_wal_chmod444_and_corrupt_db(tmp_path: Path) -> None:
    # 1. Active writable WAL DB: mode=ro reads newly committed WAL turns live.
    live_db = tmp_path / "live.sqlite"
    with SessionStore(live_db) as store:
        raw = json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "one"}]})
        norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/chat/completions")
        store.record_turn(
            CapturedTurn(
                turn_id="lw-1",
                session_id="live-s",
                seq_num=1,
                timestamp_utc="2026-12-27T00:00:01+00:00",
                provider=ProviderFormat.OPENAI_CHAT,
                endpoint="/v1/chat/completions",
                model="gpt-4o",
                ttft_ms=5.0,
                total_latency_ms=10.0,
                status_code=200,
                streamed=False,
                request_raw_json=raw,
                normalized_payload=norm,
                telemetry=CacheTelemetry(prompt_tokens=16, cached_tokens=0),
            )
        )
        sid, turns_1 = read_turns_readonly(live_db)
        assert sid == "live-s"
        assert len(turns_1) == 1

        store.record_turn(
            CapturedTurn(
                turn_id="lw-2",
                session_id="live-s",
                seq_num=2,
                timestamp_utc="2026-12-27T00:00:02+00:00",
                provider=ProviderFormat.OPENAI_CHAT,
                endpoint="/v1/chat/completions",
                model="gpt-4o",
                ttft_ms=6.0,
                total_latency_ms=11.0,
                status_code=200,
                streamed=False,
                request_raw_json=raw,
                normalized_payload=norm,
                telemetry=CacheTelemetry(prompt_tokens=16, cached_tokens=16),
            )
        )
        _, turns_2 = read_turns_readonly(live_db)
        assert len(turns_2) == 2

    # 2. chmod 444 DB inside read-only dir (POSIX) -> watch --once still succeeds cleanly.
    if os.name == "posix":
        ro_dir = tmp_path / "ro_dir"
        ro_dir.mkdir()
        ro_db = ro_dir / "locked.sqlite"
        with SessionStore(ro_db) as store:
            raw = json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "ro"}]})
            norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/chat/completions")
            store.record_turn(
                CapturedTurn(
                    turn_id="ro-1",
                    session_id="ro-sess",
                    seq_num=1,
                    timestamp_utc="2026-12-27T00:00:01+00:00",
                    provider=ProviderFormat.OPENAI_CHAT,
                    endpoint="/v1/chat/completions",
                    model="gpt-4o",
                    ttft_ms=5.0,
                    total_latency_ms=10.0,
                    status_code=200,
                    streamed=False,
                    request_raw_json=raw,
                    normalized_payload=norm,
                    telemetry=CacheTelemetry(prompt_tokens=16, cached_tokens=0),
                )
            )
        os.chmod(ro_db, 0o444)
        os.chmod(ro_dir, 0o555)
        try:
            res_ro = runner.invoke(cli_main.app, ["watch", str(ro_db), "--once"])
            assert res_ro.exit_code == 0
            assert "kvseam live dashboard" in res_ro.output
            assert "gpt-4o" in res_ro.output
        finally:
            os.chmod(ro_dir, 0o755)
            os.chmod(ro_db, 0o644)

    # 3. Corrupt SQLite file -> exit code 1 with clean message and no traceback.
    corrupt_db = tmp_path / "corrupt.sqlite"
    corrupt_db.write_bytes(b"this is definitely not a sqlite database" * 10)
    res_corrupt = runner.invoke(cli_main.app, ["watch", str(corrupt_db), "--once"])
    assert res_corrupt.exit_code == 1
    assert "Cannot read SQLite database" in res_corrupt.output
    assert "Traceback" not in res_corrupt.output


def test_live_dashboard_skips_simulation_and_initial_panel_reflects_surgical_heal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import kvseam.report.live as live_mod

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("simulate_what_if must not run when include_simulation=False")

    monkeypatch.setattr(live_mod, "simulate_what_if", _boom)
    render_live_dashboard((), session_id="s", target_label="t", include_simulation=False)

    # Initial live panel must show HEAL when --pin-cache-key is set even without --heal.
    captured_initial: list[Any] = []

    class _FakeLive:
        def __init__(self, initial: Any, **_kwargs: Any) -> None:
            captured_initial.append(initial)

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def update(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    monkeypatch.setattr(cli_main, "Live", _FakeLive)
    monkeypatch.setattr(cli_main.uvicorn, "run", lambda *_a, **_kw: None)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    cli_main.proxy_cmd(
        upstream="http://127.0.0.1:9",
        host="127.0.0.1",
        port=8787,
        db=tmp_path / "live_pin.sqlite",
        session=None,
        heal=False,
        heal_volatile_system=False,
        pin_cache_key="stable-lane",
        redact=False,
        live=True,
    )
    assert len(captured_initial) == 1
    c = Console(width=120, record=True)
    c.print(captured_initial[0])
    assert "HEAL" in c.export_text()


@pytest.mark.asyncio
async def test_proxy_redact_sanitizes_upstream_all_query_params_and_runtime_options(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "redact_strict.sqlite"
    jsonl_path = tmp_path / "redact_strict.jsonl"
    upstream_app, _ = create_mock_upstream(block_size=16)
    store = SessionStore(db_path)

    secret_upstream = (
        "https://UPSTREAM_USER_SECRET:UPSTREAM_PASS_SECRET@mock-upstream"
        "?api_key=UPSTREAM_APIKEY_SECRET&tenant=UPSTREAM_TENANT_SECRET"
    )
    config = ProxyConfig(
        upstream_url=secret_upstream,
        db_path=db_path,
        session_id="redact-strict",
        redact=True,
    )
    proxy_app = create_proxy_app(
        config,
        store=store,
        transport=httpx.ASGITransport(app=upstream_app),
    )

    query_secrets = {
        "password": "VAL_PASSWORD_1",
        "passwd": "VAL_PASSWD_2",
        "jwt": "VAL_JWT_3",
        "bearer": "VAL_BEARER_4",
        "authorization": "VAL_AUTHZ_5",
        "sig": "VAL_SIG_6",
        "signature": "VAL_SIGNATURE_7",
        "x-api-key": "VAL_XAPIKEY_8",
        "client_secret": "VAL_CSECRET_9",
        "session": "VAL_SESSION_10",
        "tenant": "VAL_CUSTOM_TENANT_11",
        "email": "user_secret@example.com",
    }
    qs = "&".join(f"{k}={v}" for k, v in query_secrets.items())

    payload = {
        "model": "gpt-4o",
        "prompt_cache_key": "RUNTIME_SECRET_CACHE_KEY",
        "prompt_cache_retention": "24h",
        "prompt_cache_options": {"namespace": "RUNTIME_SECRET_NAMESPACE"},
        "tool_choice": {"type": "function", "function": {"name": "SECRET_FORCED_TOOL"}},
        "cache_prompt": True,
        "id_slot": 3,
        "messages": [{"role": "user", "content": "hello"}],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app),
        base_url="http://kvseam-proxy",
    ) as client:
        resp = await client.post(f"/v1/chat/completions?{qs}", json=payload)
        assert resp.status_code == 200

    sess = store.get_session("redact-strict")
    assert sess is not None
    assert sess.upstream_url == "https://mock-upstream?api_key=REDACTED&tenant=REDACTED"

    turns = store.list_turns("redact-strict")
    assert len(turns) == 1
    turn = turns[0]
    for param_name in query_secrets:
        assert f"{param_name}=REDACTED" in turn.endpoint

    assert turn.normalized_payload is not None
    opts = dict(turn.normalized_payload.runtime_options)
    assert opts["cache_prompt"] == "true"
    assert opts["id_slot"] == "3"
    assert opts["prompt_cache_retention"] == '"24h"'
    assert opts["prompt_cache_key"].startswith("sha256:")
    assert opts["prompt_cache_options"].startswith("sha256:")
    assert opts["tool_choice"].startswith("sha256:")

    store.export_jsonl(jsonl_path, session_id="redact-strict")
    store.close()

    forbidden_bytes = [
        b"UPSTREAM_USER_SECRET",
        b"UPSTREAM_PASS_SECRET",
        b"UPSTREAM_APIKEY_SECRET",
        b"UPSTREAM_TENANT_SECRET",
        b"RUNTIME_SECRET_CACHE_KEY",
        b"RUNTIME_SECRET_NAMESPACE",
        b"SECRET_FORCED_TOOL",
        *[v.encode("ascii") for v in query_secrets.values()],
    ]
    candidates = [db_path, jsonl_path]
    wal_path = Path(f"{db_path}-wal")
    if wal_path.exists():
        candidates.append(wal_path)
    for file_path in candidates:
        raw = file_path.read_bytes()
        for needle in forbidden_bytes:
            assert needle not in raw, f"Leaked {needle!r} in {file_path}"


def test_redact_runtime_options_allowlist_and_unsafe_values() -> None:
    sample = NormalizedPayload(
        provider=ProviderFormat.UNKNOWN,
        model="m",
        system_blocks=(),
        tools=(),
        messages=(),
        raw_prefix_bytes=b"",
        prefix_hash="0" * 64,
        runtime_options=(
            ("options.num_ctx", "8192"),
            ("options.num_gpu", "1"),
            ("cache_prompt", "true"),
            ("id_slot", "2"),
            ("speed", '"fast"'),
            ("effort", '"high"'),
            ("prompt_cache_retention", '"24h"'),
            # Allowlisted keys stuffed with non-scalar or freeform values must be hashed.
            ("speed", '{"secret":"FREEFORM_SPEED"}'),
            ("effort", '"freeform secret with spaces"'),
            ("options.num_ctx", '"not-an-int"'),
            ("cache_prompt", "1"),
            # Non-allowlisted keys must always be hashed.
            ("thinking", '{"type":"enabled","budget":2048}'),
            ("keep_alive", '"SECRET_KEEP_ALIVE"'),
            ("tool_config", '{"allowed":"SECRET_TOOL_CFG"}'),
        ),
    )
    redacted = redact_normalized_payload(sample)
    opts = list(redacted.runtime_options)
    by_key_vals: dict[str, list[str]] = {}
    for k, v in opts:
        by_key_vals.setdefault(k, []).append(v)

    assert by_key_vals["options.num_gpu"] == ["1"]
    assert by_key_vals["id_slot"] == ["2"]
    assert by_key_vals["prompt_cache_retention"] == ['"24h"']
    assert by_key_vals["options.num_ctx"][0] == "8192"
    assert by_key_vals["options.num_ctx"][1].startswith("sha256:")
    assert by_key_vals["cache_prompt"][0] == "true"
    assert by_key_vals["cache_prompt"][1].startswith("sha256:")
    assert by_key_vals["speed"][0] == '"fast"'
    assert by_key_vals["speed"][1].startswith("sha256:")
    assert by_key_vals["effort"][0] == '"high"'
    assert by_key_vals["effort"][1].startswith("sha256:")
    assert by_key_vals["thinking"][0].startswith("sha256:")
    assert by_key_vals["keep_alive"][0].startswith("sha256:")
    assert by_key_vals["tool_config"][0].startswith("sha256:")
    for _, v in opts:
        assert "FREEFORM_SPEED" not in v
        assert "freeform secret" not in v
        assert "SECRET_KEEP_ALIVE" not in v
        assert "SECRET_TOOL_CFG" not in v
