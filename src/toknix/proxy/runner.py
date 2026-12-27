"""Background loopback proxy runner for zero-friction ``toknix wrap`` execution."""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager

import uvicorn

from toknix.proxy.app import create_proxy_app
from toknix.proxy.config import ProxyConfig


class _NoSignalServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


class BackgroundProxyServer:
    """Run the Toknix ASGI proxy on an ephemeral loopback port in a daemon thread."""

    def __init__(self, config: ProxyConfig) -> None:
        self.config = config
        self._sock: socket.socket | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def host(self) -> str:
        return self.config.host

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def openai_base_url(self) -> str:
        return f"{self.base_url}/v1"

    @property
    def anthropic_base_url(self) -> str:
        return self.base_url

    @property
    def ollama_host(self) -> str:
        return self.base_url

    def start(self, timeout_seconds: float = 5.0) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.config.host, 0))
        sock.listen(32)
        self.port = int(sock.getsockname()[1])
        self._sock = sock

        app = create_proxy_app(self.config)
        uv_config = uvicorn.Config(
            app,
            host=self.config.host,
            port=self.port,
            log_level="error",
        )
        server = _NoSignalServer(uv_config)
        self._server = server

        thread = threading.Thread(
            target=server.run,
            kwargs={"sockets": [sock]},
            daemon=True,
            name="toknix-wrap-proxy",
        )
        self._thread = thread
        thread.start()

        deadline = time.perf_counter() + timeout_seconds
        while not server.started:
            if not thread.is_alive():
                self.stop()
                raise RuntimeError("Background proxy server exited before starting")
            if time.perf_counter() >= deadline:
                self.stop()
                raise TimeoutError("Timed out waiting for background proxy server")
            time.sleep(0.01)

    def stop(self, timeout_seconds: float = 5.0) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=timeout_seconds)
            self._thread = None
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        self._server = None

    def __enter__(self) -> BackgroundProxyServer:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()


def run_wrapped_command(
    command: Sequence[str],
    config: ProxyConfig,
) -> int:
    """Run *command* with LLM base URL env vars pointed at an ephemeral Toknix proxy."""
    if not command:
        raise ValueError("Wrapped command must not be empty")
    with BackgroundProxyServer(config) as srv:
        env = os.environ.copy()
        env["OPENAI_BASE_URL"] = srv.openai_base_url
        env["ANTHROPIC_BASE_URL"] = srv.anthropic_base_url
        env["OLLAMA_HOST"] = srv.ollama_host
        proc = subprocess.run(list(command), env=env, check=False)
        return int(proc.returncode)


__all__ = ["BackgroundProxyServer", "run_wrapped_command"]
