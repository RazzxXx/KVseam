"""End-to-end tests for the async fail-open proxy, KV-cache mock, and CLI."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import re
import socket
import threading
import time
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from mock_upstream import MockKVCacheEngine, create_mock_upstream
from rich.console import Console
from starlette.applications import Starlette
from typer.testing import CliRunner

from kvseam.cli.main import app as cli_app
from kvseam.cli.main import render_proxy_banner, render_turn_summary
from kvseam.models import (
    CacheTelemetry,
    CapturedTurn,
    ProviderFormat,
    TokenCountMode,
)
from kvseam.proxy import ProxyConfig, create_proxy_app, is_loopback_host, validate_upstream_url
from kvseam.proxy import app as proxy_app_mod
from kvseam.store import SessionStore


def _words(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(count))


def _sqlite_all_bytes(db_path: Path) -> bytes:
    data = db_path.read_bytes() if db_path.exists() else b""
    wal_path = Path(f"{db_path}-wal")
    if wal_path.exists():
        data += wal_path.read_bytes()
    return data


def test_mock_kv_cache_lru_eviction() -> None:
    engine = MockKVCacheEngine(block_size=16, max_blocks=2)
    block_a = _words("a", 16)
    block_b = _words("b", 16)
    block_c = _words("c", 16)

    # Cold insert A (1 block)
    r1 = engine.evaluate(block_a.split())
    assert r1.cached_tokens == 0
    assert r1.total_blocks == 1

    # Hit A
    r2 = engine.evaluate(block_a.split())
    assert r2.cached_tokens == 16

    # Insert B (2 blocks total, at capacity)
    r3 = engine.evaluate(block_b.split())
    assert r3.cached_tokens == 0
    assert engine.cached_block_count == 2

    # Touch A so B becomes least recently used
    assert engine.evaluate(block_a.split()).cached_tokens == 16

    # Insert C -> evicts B, keeps A and C
    assert engine.evaluate(block_c.split()).cached_tokens == 0
    assert engine.cached_block_count == 2

    assert engine.evaluate(block_a.split()).cached_tokens == 16
    assert engine.evaluate(block_b.split()).cached_tokens == 0


async def test_proxy_sse_byte_exact_openai_and_anthropic(tmp_path: Path) -> None:
    db_file = tmp_path / "byte_exact.sqlite"
    upstream_direct, _ = create_mock_upstream(block_size=16)
    upstream_proxied, _ = create_mock_upstream(block_size=16)

    proxy_app = create_proxy_app(
        ProxyConfig(upstream_url="http://mock.local", db_path=db_file, session_id="s-exact"),
        transport=httpx.ASGITransport(app=upstream_proxied),
    )

    openai_req = {
        "model": "gpt-4o-mini",
        "stream": True,
        "messages": [
            {"role": "system", "content": _words("sys", 16)},
            {"role": "user", "content": _words("usr", 4)},
        ],
    }
    anthropic_req = {
        "model": "claude-3-5-sonnet-20241022",
        "max_tokens": 64,
        "stream": True,
        "system": _words("asys", 16),
        "messages": [{"role": "user", "content": _words("ausr", 4)}],
    }

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=upstream_direct), base_url="http://mock.local"
        ) as direct_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
        ) as proxy_client,
    ):
        d_openai = await direct_client.post("/v1/chat/completions", json=openai_req)
        p_openai = await proxy_client.post("/v1/chat/completions", json=openai_req)
        assert d_openai.status_code == 200
        assert p_openai.status_code == 200
        assert p_openai.content == d_openai.content

        d_anth = await direct_client.post("/v1/messages", json=anthropic_req)
        p_anth = await proxy_client.post("/v1/messages", json=anthropic_req)
        assert d_anth.status_code == 200
        assert p_anth.status_code == 200
        assert p_anth.content == d_anth.content

    with SessionStore(db_file) as store:
        turns = store.list_turns("s-exact")
        assert len(turns) == 2
        assert turns[0].provider is ProviderFormat.OPENAI_CHAT
        assert turns[0].streamed is True
        assert turns[1].provider is ProviderFormat.ANTHROPIC_MESSAGES
        assert turns[1].streamed is True


async def test_proxy_kv_cache_hits_misses_and_llamacpp_timings(tmp_path: Path) -> None:
    db_file = tmp_path / "kv.sqlite"
    upstream_app, _ = create_mock_upstream(block_size=16, max_blocks=64)
    store = SessionStore(db_file)
    try:
        proxy_app = create_proxy_app(
            ProxyConfig(upstream_url="http://mock.local", db_path=db_file, session_id="kv-sess"),
            store=store,
            transport=httpx.ASGITransport(app=upstream_app),
        )
        shared_sys = _words("sys", 18)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
        ) as client:
            # Turn 1: cold miss
            r1 = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "stream": True,
                    "messages": [
                        {"role": "system", "content": shared_sys},
                        {"role": "user", "content": "one two"},
                    ],
                },
            )
            assert r1.status_code == 200

            # Turn 2: same prefix -> at least 16 tokens cached
            r2 = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "stream": True,
                    "messages": [
                        {"role": "system", "content": shared_sys},
                        {"role": "user", "content": "one two"},
                        {"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "next turn"},
                    ],
                },
            )
            assert r2.status_code == 200

            # Turn 3: mutated system prompt -> 0 cached tokens
            r3 = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "stream": True,
                    "messages": [
                        {"role": "system", "content": _words("mutated", 18)},
                        {"role": "user", "content": "one two"},
                    ],
                },
            )
            assert r3.status_code == 200

            # Turn 4: llama.cpp timings format (cache hit via timings.cache_n)
            r4 = await client.post(
                "/v1/chat/completions",
                headers={"x-mock-format": "llamacpp"},
                json={
                    "model": "llama3.1:8b",
                    "stream": False,
                    "messages": [
                        {"role": "system", "content": _words("mutated", 18)},
                        {"role": "user", "content": "one two"},
                    ],
                },
            )
            assert r4.status_code == 200

        turns = store.list_turns("kv-sess")
        assert len(turns) == 4
        assert turns[0].telemetry.cached_tokens == 0
        assert turns[1].telemetry.cached_tokens is not None
        assert turns[1].telemetry.cached_tokens >= 16
        assert turns[2].telemetry.cached_tokens == 0
        assert turns[3].telemetry.cached_tokens is not None
        assert turns[3].telemetry.cached_tokens >= 16
        assert turns[3].telemetry.token_count_mode is TokenCountMode.BACKEND_REPORTED
    finally:
        store.close()


@asynccontextmanager
async def _run_loopback_asgi(app: Starlette) -> AsyncIterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = int(sock.getsockname()[1])

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        deadline = time.perf_counter() + 5.0
        while not server.started:
            if task.done():
                task.result()
                raise RuntimeError("Loopback server exited before starting")
            if time.perf_counter() >= deadline:
                raise TimeoutError("Timed out waiting for loopback server to start")
            await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task
        sock.close()


async def test_proxy_measures_real_ttft_before_total_latency(tmp_path: Path) -> None:
    db_file = tmp_path / "ttft.sqlite"
    upstream_app, _ = create_mock_upstream(
        block_size=16,
        first_chunk_delay_ms=25.0,
        inter_chunk_delay_ms=30.0,
    )

    async with _run_loopback_asgi(upstream_app) as upstream_url:
        # Also exercises /v1 deduplication when upstream_url already ends with /v1
        proxy_app = create_proxy_app(
            ProxyConfig(
                upstream_url=f"{upstream_url}/v1",
                db_path=db_file,
                session_id="ttft-sess",
            )
        )
        async with (
            _run_loopback_asgi(proxy_app) as proxy_url,
            httpx.AsyncClient(base_url=proxy_url) as client,
        ):
            start = time.perf_counter()
            client_first_chunk_ms: float | None = None
            chunks: list[bytes] = []
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "stream": True,
                    "messages": [{"role": "user", "content": _words("u", 16)}],
                },
            ) as resp:
                assert resp.status_code == 200
                async for chunk in resp.aiter_raw():
                    if chunk:
                        if client_first_chunk_ms is None:
                            client_first_chunk_ms = (time.perf_counter() - start) * 1000.0
                        chunks.append(chunk)
            client_total_ms = (time.perf_counter() - start) * 1000.0

    full_body = b"".join(chunks)
    assert b"data: [DONE]\n\n" in full_body
    assert client_first_chunk_ms is not None
    assert client_total_ms - client_first_chunk_ms >= 35.0

    with SessionStore(db_file) as store:
        turns = store.list_turns("ttft-sess")
        assert len(turns) == 1
        turn = turns[0]
        assert turn.ttft_ms is not None
        assert turn.ttft_ms >= 15.0
        assert turn.total_latency_ms - turn.ttft_ms >= 35.0
        assert turn.telemetry.token_count_mode is TokenCountMode.BACKEND_REPORTED
        assert turn.telemetry.prompt_tokens is not None
        assert turn.telemetry.cached_tokens == 0


async def test_proxy_forwards_but_never_persists_secrets(tmp_path: Path) -> None:
    db_file = tmp_path / "secrets.sqlite"
    upstream_app, state = create_mock_upstream(block_size=16)
    openai_secret = "sk-secret-openai-999"
    anth_secret = "sk-ant-secret-888"

    proxy_app = create_proxy_app(
        ProxyConfig(upstream_url="http://mock.local", db_path=db_file, session_id="sec-sess"),
        transport=httpx.ASGITransport(app=upstream_app),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
    ) as client:
        r1 = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {openai_secret}"},
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        )
        r2 = await client.post(
            "/v1/messages",
            headers={"x-api-key": anth_secret, "anthropic-version": "2023-06-01"},
            json={
                "model": "claude-3-5-sonnet-20241022",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r1.status_code == 200
        assert r2.status_code == 200

    # Upstream received credentials untouched
    assert state.requests[0].headers["authorization"] == f"Bearer {openai_secret}"
    assert state.requests[1].headers["x-api-key"] == anth_secret
    assert state.requests[1].headers["anthropic-version"] == "2023-06-01"

    # SQLite DB + WAL bytes must not contain either secret
    raw_db = _sqlite_all_bytes(db_file)
    assert openai_secret.encode() not in raw_db
    assert anth_secret.encode() not in raw_db


async def test_proxy_fail_open_on_store_parser_and_malformed_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "failopen.sqlite"
    upstream_app, state = create_mock_upstream(block_size=16)

    # 1. Force store.record_turn to fail -> SSE stream still returns HTTP 200 intact
    store = SessionStore(db_file)
    try:

        def _broken_record(_turn: CapturedTurn) -> CapturedTurn:
            raise RuntimeError("disk full")

        monkeypatch.setattr(store, "record_turn", _broken_record)
        proxy_store_fail = create_proxy_app(
            ProxyConfig(upstream_url="http://mock.local", db_path=db_file, session_id="fo-1"),
            store=store,
            transport=httpx.ASGITransport(app=upstream_app),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=proxy_store_fail), base_url="http://proxy.local"
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert resp.status_code == 200
            assert b"data: [DONE]\n\n" in resp.content
    finally:
        store.close()

    # 2. Force parse_request_payload to fail -> HTTP 200 intact AND proxy_error recorded
    def _broken_parse(*_args: object, **_kwargs: object) -> object:
        raise ValueError("parser exploded")

    monkeypatch.setattr(proxy_app_mod, "parse_request_payload", _broken_parse)
    db_file_2 = tmp_path / "failopen_parse.sqlite"
    proxy_parse_fail = create_proxy_app(
        ProxyConfig(upstream_url="http://mock.local", db_path=db_file_2, session_id="fo-2"),
        transport=httpx.ASGITransport(app=upstream_app),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_parse_fail), base_url="http://proxy.local"
    ) as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp.status_code == 200
        assert b"Hello " in resp.content
        assert b"data: [DONE]\n\n" in resp.content

    with SessionStore(db_file_2) as store_2:
        turns = store_2.list_turns("fo-2")
        assert len(turns) == 1
        assert turns[0].proxy_error is not None
        assert "parser exploded" in turns[0].proxy_error

    # 3. Malformed JSON request body forwarded intact to upstream
    monkeypatch.undo()
    db_file_3 = tmp_path / "failopen_badjson.sqlite"
    proxy_bad = create_proxy_app(
        ProxyConfig(upstream_url="http://mock.local", db_path=db_file_3, session_id="fo-3"),
        transport=httpx.ASGITransport(app=upstream_app),
    )
    bad_bytes = b"{not valid json"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_bad), base_url="http://proxy.local"
    ) as client:
        resp = await client.post(
            "/v1/chat/completions",
            content=bad_bytes,
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 200
    assert state.requests[-1].body == bad_bytes
    assert json.loads(resp.content)["choices"][0]["message"]["content"] == "Hello from mock"


def test_cli_proxy_help_banner_and_turn_summary() -> None:
    runner = CliRunner()
    result = runner.invoke(cli_app, ["proxy", "--help"])
    assert result.exit_code == 0
    help_text = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    for flag in ("--upstream", "--host", "--port", "--db", "--session"):
        assert flag in help_text

    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    cfg = ProxyConfig(
        upstream_url="http://127.0.0.1:11434",
        host="127.0.0.1",
        port=8787,
        db_path=Path("trace.sqlite"),
        session_id="demo-1",
    )
    render_proxy_banner(cfg, console)
    banner_out = buf.getvalue()
    assert "http://127.0.0.1:8787" in banner_out
    assert "http://127.0.0.1:11434" in banner_out
    assert "OPENAI_BASE_URL=http://127.0.0.1:8787/v1" in banner_out
    assert "ANTHROPIC_BASE_URL=http://127.0.0.1:8787" in banner_out

    turn = CapturedTurn(
        turn_id="t1",
        session_id="demo-1",
        seq_num=1,
        timestamp_utc="2026-12-27T00:00:00+00:00",
        provider=ProviderFormat.OPENAI_CHAT,
        endpoint="/v1/chat/completions",
        model="gpt-4o-mini",
        ttft_ms=14.2,
        total_latency_ms=42.8,
        status_code=200,
        streamed=True,
        request_raw_json="{}",
        normalized_payload=None,
        telemetry=CacheTelemetry(
            prompt_tokens=64,
            cached_tokens=48,
            completion_tokens=8,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
        ),
        proxy_error=None,
    )
    render_turn_summary(turn, console)
    summary_out = buf.getvalue()
    assert "#1" in summary_out
    assert "48/64" in summary_out
    assert "75%" in summary_out


def test_mock_kv_cache_ttl_expiry_clock() -> None:
    now = [100.0]
    engine = MockKVCacheEngine(
        block_size=16, max_blocks=16, clock=lambda: now[0], ttl_seconds=300.0
    )
    toks = _words("ttl", 16).split()
    assert engine.evaluate(toks).cached_tokens == 0
    now[0] = 200.0
    assert engine.evaluate(toks).cached_tokens == 16
    now[0] = 505.0
    assert engine.evaluate(toks).cached_tokens == 0


async def test_proxy_gemini_json_sse_and_query_secret_redaction(tmp_path: Path) -> None:
    db_file = tmp_path / "gemini_sec.sqlite"
    jsonl_file = tmp_path / "gemini_sec.jsonl"
    upstream_app, state = create_mock_upstream(block_size=16, max_blocks=64)
    query_secret = "SECRET_GEMINI_KEY_98765"
    header_secret = "SECRET_GOOG_HEADER_54321"

    proxy_app = create_proxy_app(
        ProxyConfig(upstream_url="http://mock.local", db_path=db_file, session_id="gem-sec"),
        transport=httpx.ASGITransport(app=upstream_app),
    )

    body = {
        "systemInstruction": {"parts": [{"text": _words("gsys", 20)}]},
        "contents": [{"role": "user", "parts": [{"text": "Explain KV cache"}]}],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
    ) as client:
        r_json = await client.post(
            f"/v1beta/models/gemini-2.5-flash:generateContent?key={query_secret}",
            headers={"x-goog-api-key": header_secret},
            json=body,
        )
        r_sse = await client.post(
            f"/v1beta/models/gemini-2.5-flash:streamGenerateContent?key={query_secret}&alt=sse",
            headers={"x-goog-api-key": header_secret},
            json=body,
        )
        assert r_json.status_code == 200
        assert r_sse.status_code == 200
        assert b"Hello " in r_sse.content

    # Upstream received real secrets in flight
    assert query_secret in state.requests[0].path
    assert state.requests[0].headers["x-goog-api-key"] == header_secret
    assert query_secret in state.requests[1].path
    assert state.requests[1].headers["x-goog-api-key"] == header_secret

    with SessionStore(db_file) as store:
        turns = store.list_turns("gem-sec")
        assert len(turns) == 2
        assert turns[0].provider is ProviderFormat.GEMINI_GENERATE
        assert turns[0].model == "gemini-2.5-flash"
        assert turns[0].endpoint == "/v1beta/models/gemini-2.5-flash:generateContent?key=REDACTED"
        assert turns[0].telemetry.cached_tokens == 0
        assert turns[1].endpoint == (
            "/v1beta/models/gemini-2.5-flash:streamGenerateContent?key=REDACTED&alt=sse"
        )
        assert turns[1].streamed is True
        assert turns[1].telemetry.cached_tokens is not None
        assert turns[1].telemetry.cached_tokens >= 16
        store.export_jsonl(jsonl_file, session_id="gem-sec")

    # Neither SQLite (+WAL) nor JSONL may contain either secret
    raw_db = _sqlite_all_bytes(db_file)
    raw_jsonl = jsonl_file.read_bytes()
    for blob in (raw_db, raw_jsonl):
        assert query_secret.encode() not in blob
        assert header_secret.encode() not in blob


async def _send_raw_asgi_request(
    app: Starlette,
    *,
    method: str = "GET",
    path: str,
    raw_path: bytes | None = None,
    query_string: bytes = b"",
) -> tuple[int, bytes]:
    scope: dict[str, object] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "query_string": query_string,
        "headers": [(b"host", b"proxy.local")],
        "server": ("proxy.local", 80),
    }
    if raw_path is not None:
        scope["raw_path"] = raw_path

    sent_req = False
    status_code = 0
    body_parts: list[bytes] = []

    async def receive() -> dict[str, object]:
        nonlocal sent_req
        if not sent_req:
            sent_req = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])  # type: ignore[arg-type]
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if isinstance(chunk, bytes):
                body_parts.append(chunk)

    await app(scope, receive, send)
    return status_code, b"".join(body_parts)


async def test_proxy_blocks_path_traversal_and_raw_encodings(tmp_path: Path) -> None:
    db_file = tmp_path / "traversal.sqlite"
    upstream_app, state = create_mock_upstream(block_size=16)
    proxy_app = create_proxy_app(
        ProxyConfig(upstream_url="http://mock.local/api/v1", db_path=db_file, session_id="trv"),
        transport=httpx.ASGITransport(app=upstream_app),
    )

    raw_cases: list[tuple[str, bytes | None]] = [
        ("/v1/../admin", None),
        ("/v1/admin", b"/v1/../admin"),
        ("/v1/admin", b"/v1/%2e%2e/admin"),
        ("/v1/admin", b"/v1/%252e%252e/admin"),
        ("/v1/admin", b"/v1\\..\\admin"),
        ("/v1/admin", b"/v1/%5c/admin"),
        ("/v1/admin", b"/v1/%255c/admin"),
        ("//evil.com/v1/chat", b"//evil.com/v1/chat"),
    ]
    for path, raw_path in raw_cases:
        status, body = await _send_raw_asgi_request(proxy_app, path=path, raw_path=raw_path)
        assert status == 400, f"Expected 400 for path={path!r}, raw_path={raw_path!r}"
        assert json.loads(body)["error"] == "invalid_path"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
    ) as client:
        for req_path in (
            "/v1/%2e%2e/secret",
            "/v1/%252e%252e/secret",
            "/v1/%5c/secret",
        ):
            resp = await client.get(req_path)
            assert resp.status_code == 400

    assert state.requests == []

    # Direct boundary check in _build_target_url against prefixed upstream
    base = httpx.URL("http://mock.local/api/v1")
    with pytest.raises(ValueError, match="escapes upstream origin or prefix"):
        proxy_app_mod._build_target_url(base, "/../admin", "")


def test_proxy_validates_upstream_scheme_and_warns_non_loopback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "scheme.sqlite"
    for bad_url in (
        "file:///etc/passwd",
        "ftp://mock.local",
        "javascript:alert(1)",
        "http:///no-host",
        "",
        "http://mock.local\r\nX-Injected: 1",
    ):
        with pytest.raises(ValueError):
            validate_upstream_url(bad_url)
        with pytest.raises(ValueError):
            create_proxy_app(ProxyConfig(upstream_url=bad_url, db_path=db_file))

    runner = CliRunner()
    bad_cli = runner.invoke(cli_app, ["proxy", "--upstream", "file:///etc/passwd"])
    assert bad_cli.exit_code == 2
    assert "only http/https" in bad_cli.output

    bad_wrap = runner.invoke(
        cli_app, ["wrap", "--upstream", "ftp://mock.local", "--", "python", "--version"]
    )
    assert bad_wrap.exit_code == 2
    assert "only http/https" in bad_wrap.output

    for loopback in ("127.0.0.1", "localhost", "::1", "[::1]"):
        assert is_loopback_host(loopback) is True
        create_proxy_app(
            ProxyConfig(upstream_url="http://127.0.0.1:9", host=loopback, db_path=db_file)
        )
    assert capsys.readouterr().err == ""

    for non_loopback in ("0.0.0.0", "192.168.1.10"):
        assert is_loopback_host(non_loopback) is False
        create_proxy_app(
            ProxyConfig(upstream_url="http://127.0.0.1:9", host=non_loopback, db_path=db_file)
        )
        err = capsys.readouterr().err
        assert "WARNING:" in err
        assert non_loopback in err


async def test_proxy_sanitizes_banner_502_and_expanded_query_params(tmp_path: Path) -> None:
    secret_upstream = (
        "https://alice:superpass@mock.local?api_key=UP_KEY&tenant=acme_tenant&session=UP_SESS"
    )
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    render_proxy_banner(
        ProxyConfig(upstream_url=secret_upstream, redact=False, db_path=tmp_path / "b.sqlite"),
        console,
    )
    banner_out = buf.getvalue()
    assert "alice" not in banner_out
    assert "superpass" not in banner_out
    assert "UP_KEY" not in banner_out
    assert "UP_SESS" not in banner_out
    assert "api_key=REDACTED" in banner_out
    assert "session=REDACTED" in banner_out
    assert "tenant=acme_tenant" in banner_out

    def _failing_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "failed connecting to https://alice:superpass@mock.local"
            "?password=PW1&tenant=acme_tenant&jwt=JWT1",
            request=request,
        )

    for redact_mode in (False, True):
        app_502 = create_proxy_app(
            ProxyConfig(
                upstream_url="https://alice:superpass@mock.local",
                db_path=tmp_path / f"err_{redact_mode}.sqlite",
                redact=redact_mode,
            ),
            transport=httpx.MockTransport(_failing_transport),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_502), base_url="http://proxy.local"
        ) as client:
            resp = await client.post("/v1/chat/completions", json={"model": "m", "messages": []})
            assert resp.status_code == 502
            detail = resp.json()["detail"]
            assert "alice" not in detail
            assert "superpass" not in detail
            assert "PW1" not in detail
            assert "JWT1" not in detail
            assert "password=REDACTED" in detail
            assert "jwt=REDACTED" in detail
            if redact_mode:
                assert "acme_tenant" not in detail
                assert "tenant=REDACTED" in detail
            else:
                assert "tenant=acme_tenant" in detail

    # Non-redact mode still redacts all expanded sensitive params while keeping alt=sse
    upstream_app, _ = create_mock_upstream(block_size=16)
    db_file = tmp_path / "nonredact_q.sqlite"
    proxy_app = create_proxy_app(
        ProxyConfig(upstream_url="http://mock.local", db_path=db_file, session_id="nrq"),
        transport=httpx.ASGITransport(app=upstream_app),
    )
    qs = (
        "password=P1&passwd=P2&jwt=J3&bearer=B4&authorization=A5"
        "&sig=S6&signature=S7&x-api-key=X8&client_secret=C9&session=SE10&alt=sse"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
    ) as client:
        resp = await client.post(
            f"/v1beta/models/gemini-2.5-flash:streamGenerateContent?{qs}",
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert resp.status_code == 200
    with SessionStore(db_file) as store:
        ep = store.list_turns("nrq")[0].endpoint
        for name in (
            "password",
            "passwd",
            "jwt",
            "bearer",
            "authorization",
            "sig",
            "signature",
            "x-api-key",
            "client_secret",
            "session",
        ):
            assert f"{name}=REDACTED" in ep
        assert "alt=sse" in ep
    raw_db = _sqlite_all_bytes(db_file)
    for val in (b"P1", b"P2", b"J3", b"B4", b"A5", b"S6", b"S7", b"X8", b"C9", b"SE10"):
        assert val not in raw_db


class _FaultyAsyncByteStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        *,
        error: BaseException | None = None,
        started_event: asyncio.Event | None = None,
        release_event: asyncio.Event | None = None,
    ) -> None:
        self._chunks = chunks
        self._error = error
        self._started_event = started_event
        self._release_event = release_event

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        if self._started_event is not None:
            self._started_event.set()
        if self._release_event is not None:
            await self._release_event.wait()
        if self._error is not None:
            raise self._error

    async def aclose(self) -> None:
        return None


async def test_proxy_sse_midstream_errors_and_cancellation_persisted(tmp_path: Path) -> None:
    sse_first = b'data: {"choices":[{"delta":{"content":"part1"}}]}\n\n'
    cases = [
        ("proto", httpx.RemoteProtocolError("peer reset"), "stream_error:RemoteProtocolError"),
        ("timeout", httpx.ReadTimeout("timed out"), "stream_timeout:ReadTimeout"),
    ]
    for label, exc, expected_err in cases:
        db_file = tmp_path / f"sse_{label}.sqlite"

        def _handler(
            _request: httpx.Request,
            *,
            _exc: BaseException = exc,
        ) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_FaultyAsyncByteStream([sse_first], error=_exc),
            )

        proxy_app = create_proxy_app(
            ProxyConfig(upstream_url="http://mock.local", db_path=db_file, session_id=label),
            transport=httpx.MockTransport(_handler),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
        ) as client:
            with pytest.raises(type(exc)):
                await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "stream": True,
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )

        with SessionStore(db_file) as store:
            turns = store.list_turns(label)
            assert len(turns) == 1
            assert turns[0].proxy_error is not None
            assert expected_err in turns[0].proxy_error

    # Real mid-stream task cancellation must still persist via asyncio.shield
    cancel_db = tmp_path / "sse_cancel.sqlite"
    started = asyncio.Event()
    never_release = asyncio.Event()

    def _cancel_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_FaultyAsyncByteStream(
                [sse_first],
                started_event=started,
                release_event=never_release,
            ),
        )

    cancel_app = create_proxy_app(
        ProxyConfig(upstream_url="http://mock.local", db_path=cancel_db, session_id="cancel"),
        transport=httpx.MockTransport(_cancel_handler),
    )

    async def _run_raw_sse_and_cancel() -> None:
        body = json.dumps(
            {
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode("utf-8")
        scope: dict[str, object] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "query_string": b"",
            "headers": [
                (b"host", b"proxy.local"),
                (b"content-type", b"application/json"),
            ],
            "server": ("proxy.local", 80),
        }
        sent = False
        keep_open = asyncio.Event()

        async def receive() -> dict[str, object]:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await keep_open.wait()
            return {"type": "http.disconnect"}

        async def send(_message: dict[str, object]) -> None:
            return None

        await cancel_app(scope, receive, send)

    task = asyncio.create_task(_run_raw_sse_and_cancel())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Allow shielded background persist task to finish writing to SQLite.
    for _ in range(50):
        if cancel_db.exists():
            with SessionStore(cancel_db) as store:
                turns = store.list_turns("cancel")
                if turns:
                    break
        await asyncio.sleep(0.02)

    with SessionStore(cancel_db) as store:
        turns = store.list_turns("cancel")
        assert len(turns) == 1
        assert turns[0].proxy_error is not None
        assert "stream_cancelled:CancelledError" in turns[0].proxy_error


async def test_proxy_max_capture_bytes_and_gzip_bomb_passthrough(tmp_path: Path) -> None:
    cap = 1024
    # 1. Oversized request body (> max_capture_bytes) forwarded intact, truncated in SQLite.
    req_db = tmp_path / "req_cap.sqlite"
    received_bodies: list[bytes] = []

    async def _echo_handler(request: httpx.Request) -> httpx.Response:
        received_bodies.append(await request.aread())
        return httpx.Response(200, json={"ok": True, "usage": {"prompt_tokens": 10}})

    req_app = create_proxy_app(
        ProxyConfig(
            upstream_url="http://mock.local",
            db_path=req_db,
            session_id="req-cap",
            max_capture_bytes=cap,
        ),
        transport=httpx.MockTransport(_echo_handler),
    )
    large_req = json.dumps(
        {"model": "gpt-4o", "messages": [{"role": "user", "content": "A" * 4096}]}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=req_app), base_url="http://proxy.local"
    ) as client:
        r_req = await client.post(
            "/v1/chat/completions",
            content=large_req.encode("utf-8"),
            headers={"content-type": "application/json"},
        )
        assert r_req.status_code == 200
    assert received_bodies == [large_req.encode("utf-8")]
    with SessionStore(req_db) as store:
        turn = store.list_turns("req-cap")[0]
        assert json.loads(turn.request_raw_json)["truncated"] is True
        assert turn.proxy_error is not None
        assert "request_too_large" in turn.proxy_error
    assert b"A" * 1024 not in _sqlite_all_bytes(req_db)

    # 2. Oversized non-streaming response & gzip decompression bomb (> max_capture_bytes).
    resp_db = tmp_path / "resp_cap.sqlite"
    large_payload = json.dumps({"text": "Z" * 16384}).encode("utf-8")
    gzipped = gzip.compress(large_payload)
    assert len(gzipped) < cap < len(large_payload)

    def _resp_handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("x-mode") == "gzip":
            return httpx.Response(
                200,
                headers={"content-type": "application/json", "content-encoding": "gzip"},
                stream=_FaultyAsyncByteStream([gzipped]),
            )
        return httpx.Response(
            200,
            headers={
                "content-type": "application/json",
                "content-length": str(len(large_payload)),
            },
            stream=_FaultyAsyncByteStream([large_payload]),
        )

    resp_app = create_proxy_app(
        ProxyConfig(
            upstream_url="http://mock.local",
            db_path=resp_db,
            session_id="resp-cap",
            max_capture_bytes=cap,
        ),
        transport=httpx.MockTransport(_resp_handler),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=resp_app), base_url="http://proxy.local"
    ) as client:
        r_plain = await client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        )
        r_gzip = await client.post(
            "/v1/chat/completions",
            headers={"x-mode": "gzip"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_plain.status_code == 200
        assert r_plain.content == large_payload
        assert r_gzip.status_code == 200
        assert r_gzip.content == large_payload

    with SessionStore(resp_db) as store:
        turns = store.list_turns("resp-cap")
        assert len(turns) == 2
        for turn in turns:
            assert turn.proxy_error is not None
            assert "response_too_large" in turn.proxy_error


def test_proxy_runtime_get_store_thread_safe_single_init(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "concurrent_init.sqlite"
    init_count = 0
    count_lock = threading.Lock()
    real_store = SessionStore

    def _slow_store(path: Path | str) -> SessionStore:
        nonlocal init_count
        time.sleep(0.05)
        with count_lock:
            init_count += 1
        return real_store(path)

    monkeypatch.setattr(proxy_app_mod, "SessionStore", _slow_store)
    runtime = proxy_app_mod._ProxyRuntime(
        ProxyConfig(upstream_url="http://mock.local", db_path=db_file, session_id="ci"),
        store=None,
        http_client=None,
        transport=None,
    )
    try:
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda _: runtime.get_store(), range(12)))
        stores = [s for s, err in results if err is None]
        assert len(stores) == 12
        assert init_count == 1
        first = stores[0]
        assert first is not None
        assert all(s is first for s in stores)
    finally:
        asyncio.run(runtime.aclose())


async def test_proxy_record_turn_failure_propagates_to_callback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream_app, _ = create_mock_upstream(block_size=16)

    for redact_mode in (False, True):
        db_file = tmp_path / f"rt_fail_{redact_mode}.sqlite"
        captured: list[CapturedTurn] = []
        with SessionStore(db_file) as store:

            def _broken(_turn: CapturedTurn) -> CapturedTurn:
                raise RuntimeError("disk full SECRET_DISK_DETAIL")

            monkeypatch.setattr(store, "record_turn", _broken)
            proxy_app = create_proxy_app(
                ProxyConfig(
                    upstream_url="http://mock.local",
                    db_path=db_file,
                    session_id=f"rtf-{redact_mode}",
                    redact=redact_mode,
                    on_turn_captured=captured.append,
                ),
                store=store,
                transport=httpx.ASGITransport(app=upstream_app),
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
            ) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert resp.status_code == 200

        assert len(captured) == 1
        err = captured[0].proxy_error
        assert err is not None
        assert "record_turn:RuntimeError" in err
        if redact_mode:
            assert "SECRET_DISK_DETAIL" not in err
        else:
            assert "SECRET_DISK_DETAIL" in err


async def test_proxy_preserves_duplicate_headers_request_and_response(tmp_path: Path) -> None:
    db_file = tmp_path / "dup_headers.sqlite"
    seen_req_custom: list[list[str]] = []
    cookie_a = "sid=abc123; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    cookie_b = "theme=dark; HttpOnly; Path=/"

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_req_custom.append(request.headers.get_list("x-custom"))
        resp_headers = [
            ("set-cookie", cookie_a),
            ("set-cookie", cookie_b),
            ("vary", "Origin"),
            ("vary", "Accept-Encoding"),
        ]
        if request.headers.get("x-stream") == "1":
            resp_headers.append(("content-type", "text/event-stream"))
            return httpx.Response(
                200,
                headers=resp_headers,
                stream=_FaultyAsyncByteStream(
                    [b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n']
                ),
            )
        resp_headers.append(("content-type", "application/json"))
        return httpx.Response(200, headers=resp_headers, content=b'{"ok":true}')

    proxy_app = create_proxy_app(
        ProxyConfig(upstream_url="http://mock.local", db_path=db_file, session_id="dup"),
        transport=httpx.MockTransport(_handler),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local"
    ) as client:
        for stream_flag in ("0", "1"):
            resp = await client.post(
                "/v1/chat/completions",
                headers=[
                    ("x-custom", "first"),
                    ("x-custom", "second"),
                    ("x-stream", stream_flag),
                ],
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert resp.status_code == 200
            assert resp.headers.get_list("set-cookie") == [cookie_a, cookie_b]
            assert resp.headers.get_list("vary") == ["Origin", "Accept-Encoding"]
            assert len(resp.headers.get_list("content-type")) == 1

    assert seen_req_custom == [["first", "second"], ["first", "second"]]
