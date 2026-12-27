"""E2E tests for toknix wrap and toknix doctor against the mock KV-cache upstream."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import uvicorn
from mock_upstream import create_mock_upstream
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from typer.testing import CliRunner

from toknix.cli.main import app as cli_app
from toknix.proxy import arun_doctor_probe
from toknix.store import SessionStore

runner = CliRunner()


@contextmanager
def _run_threaded_asgi(app: Starlette) -> Iterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = int(sock.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.perf_counter() + 5.0
    while not server.started:
        if not thread.is_alive():
            sock.close()
            raise RuntimeError("Mock server exited before starting")
        if time.perf_counter() >= deadline:
            server.should_exit = True
            thread.join(timeout=5.0)
            sock.close()
            raise TimeoutError("Timed out starting mock server")
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


def test_cli_wrap_injects_env_captures_ollama_and_propagates_exit_code(tmp_path: Path) -> None:
    upstream_app, _ = create_mock_upstream(block_size=16, max_blocks=64)
    db_file = tmp_path / "wrap.sqlite"

    child_script = (
        "import json, os, urllib.request\n"
        "for k in ('OPENAI_BASE_URL', 'ANTHROPIC_BASE_URL', 'OLLAMA_HOST'):\n"
        "    assert os.environ[k].startswith('http://127.0.0.1:'), k\n"
        "host = os.environ['OLLAMA_HOST']\n"
        "prefix = ' '.join(f'p{i}' for i in range(24))\n"
        "for msg in ('first', 'second'):\n"
        "    body = json.dumps({'model': 'llama3.1:8b', 'stream': False, "
        "'messages': [{'role': 'system', 'content': prefix}, "
        "{'role': 'user', 'content': msg}]}).encode()\n"
        "    req = urllib.request.Request(f'{host}/api/chat', data=body, "
        "headers={'content-type': 'application/json'}, method='POST')\n"
        "    with urllib.request.urlopen(req, timeout=10) as resp:\n"
        "        assert resp.status == 200\n"
    )

    with _run_threaded_asgi(upstream_app) as upstream_url:
        res_ok = runner.invoke(
            cli_app,
            [
                "wrap",
                "--upstream",
                upstream_url,
                "--db",
                str(db_file),
                "--session",
                "wrap-e2e",
                "--",
                sys.executable,
                "-c",
                child_script,
            ],
        )
        assert res_ok.exit_code == 0, res_ok.output
        assert "toknix report" in res_ok.output

        res_fail = runner.invoke(
            cli_app,
            [
                "wrap",
                "--upstream",
                upstream_url,
                "--db",
                str(db_file),
                "--session",
                "wrap-fail",
                "--",
                sys.executable,
                "-c",
                "import sys; sys.exit(7)",
            ],
        )
        assert res_fail.exit_code == 7

    with SessionStore(db_file) as store:
        turns = store.list_turns("wrap-e2e")
        assert len(turns) == 2
        assert turns[0].telemetry.cached_tokens == 0
        assert turns[1].telemetry.cached_tokens is not None
        assert turns[1].telemetry.cached_tokens >= 16


def test_doctor_probe_openai_anthropic_ollama_and_cli_json() -> None:
    upstream_app, _ = create_mock_upstream(block_size=16, max_blocks=64)
    transport = httpx.ASGITransport(app=upstream_app)

    async def _run_all() -> None:
        oa = await arun_doctor_probe(
            "http://mock.local",
            provider="openai",
            model="gpt-4o-mini",
            prefix_tokens=64,
            transport=transport,
        )
        assert oa.reachable is True
        assert oa.cache_telemetry_present is True
        assert oa.cache_hit_observed is True
        assert oa.turn2_telemetry is not None
        assert oa.turn2_telemetry.cached_tokens is not None
        assert oa.turn2_telemetry.cached_tokens >= 16

        an = await arun_doctor_probe(
            "http://mock.local",
            provider="anthropic",
            model="claude-3-5-sonnet-20241022",
            prefix_tokens=64,
            transport=transport,
        )
        assert an.reachable is True
        assert an.cache_telemetry_present is True
        assert an.cache_hit_observed is True

        ol = await arun_doctor_probe(
            "http://mock.local:11434",
            provider="auto",
            model="llama3.1:8b",
            prefix_tokens=64,
            transport=transport,
        )
        assert ol.reachable is True
        assert ol.provider.value == "ollama_chat"
        assert ol.cache_telemetry_present is True
        assert ol.cache_hit_observed is True

        gm = await arun_doctor_probe(
            "http://generativelanguage.mock.googleapis.com",
            provider="auto",
            model="gemini-2.5-flash",
            prefix_tokens=64,
            transport=transport,
        )
        assert gm.reachable is True
        assert gm.provider.value == "gemini_generate"
        assert gm.cache_telemetry_present is True
        assert gm.cache_hit_observed is True

    asyncio.run(_run_all())

    # High load_duration_ms triggers keep_alive warning
    async def _slow_load_ollama(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "model": "llama3.1:8b",
                "message": {"role": "assistant", "content": "ok"},
                "done": True,
                "prompt_eval_count": 80,
                "prompt_eval_cached_count": 0,
                "eval_count": 2,
                "load_duration": 900_000_000,
                "prompt_eval_duration": 20_000_000,
            }
        )

    slow_app = Starlette(routes=[Route("/api/chat", _slow_load_ollama, methods=["POST"])])
    with _run_threaded_asgi(slow_app) as slow_url:
        res = runner.invoke(
            cli_app,
            [
                "doctor",
                "--upstream",
                slow_url,
                "--provider",
                "ollama",
                "--prefix-tokens",
                "64",
                "--json",
            ],
        )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["reachable"] is True
    assert data["cache_hit_observed"] is False
    assert any("keep_alive" in msg for msg in data["diagnostics"])
