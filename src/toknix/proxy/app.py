"""Transparent async fail-open HTTP/SSE proxy with TTFT and cache telemetry."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from toknix.models import (
    CacheTelemetry,
    CapturedTurn,
    NormalizedPayload,
    ProviderFormat,
    SSETelemetryAccumulator,
    count_tokens,
    detect_provider,
    extract_response_telemetry,
    parse_request_payload,
    redact_normalized_payload,
    redact_raw_request_json,
)
from toknix.proxy.config import ProxyConfig
from toknix.proxy.healer import heal_request_body
from toknix.store import SessionStore

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
    }
)

_ALL_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]
_SENSITIVE_QUERY_PARAMS = frozenset(
    {"key", "api_key", "apikey", "token", "access_token", "auth", "secret"}
)
_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)([?&](?:key|api_key|apikey|token|access_token|auth|secret)=)([^&\s'\"]+)"
)


def _sanitize_endpoint_for_storage(path: str, query: str) -> str:
    if not query:
        return path
    pairs = parse_qsl(query, keep_blank_values=True)
    if not pairs:
        return path
    sanitized = [(k, "REDACTED" if k.lower() in _SENSITIVE_QUERY_PARAMS else v) for k, v in pairs]
    return f"{path}?{urlencode(sanitized)}"


def _redact_secret_query(text: str) -> str:
    return _SENSITIVE_QUERY_RE.sub(r"\1REDACTED", text)


def _sanitize_errors_for_redaction(errors: list[str]) -> str:
    sanitized: list[str] = []
    for entry in errors:
        parts = entry.split(":", 2)
        if len(parts) >= 2:
            sanitized.append(f"{parts[0]}:{parts[1]}")
        else:
            sanitized.append("internal_error")
    return "; ".join(sanitized)


def _build_target_url(upstream_url: str, path: str, query: str) -> str:
    base = upstream_url.rstrip("/")
    req_path = path if path.startswith("/") else f"/{path}"
    if base.lower().endswith("/v1") and (req_path == "/v1" or req_path.startswith("/v1/")):
        req_path = req_path[3:] or "/"
    url = f"{base}{req_path}"
    if query:
        url = f"{url}?{query}"
    return url


def _filter_headers(
    headers: Mapping[str, str],
    *,
    drop_content_encoding: bool = False,
) -> dict[str, str]:
    connection_tokens: set[str] = set()
    conn_val = headers.get("connection")
    if conn_val:
        connection_tokens = {tok.strip().lower() for tok in conn_val.split(",") if tok.strip()}

    filtered: dict[str, str] = {}
    for key, value in headers.items():
        low = key.lower()
        if low in _HOP_BY_HOP_HEADERS or low in connection_tokens:
            continue
        if drop_content_encoding and low == "content-encoding":
            continue
        filtered[key] = value
    return filtered


def _is_streaming_response(content_type: str) -> bool:
    low = content_type.lower()
    return "text/event-stream" in low or "application/x-ndjson" in low


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _fallback_telemetry(
    raw_body: bytes,
    normalized: NormalizedPayload | None,
    model: str,
) -> CacheTelemetry:
    if normalized is not None:
        text = normalized.raw_prefix_bytes.decode("utf-8", errors="replace")
    else:
        text = raw_body.decode("utf-8", errors="replace")
    counted = count_tokens(text, model=model or None)
    return CacheTelemetry(
        prompt_tokens=counted.count,
        cached_tokens=None,
        cache_creation_tokens=None,
        completion_tokens=None,
        token_count_mode=counted.mode,
        raw_usage_json=None,
    )


class _ProxyRuntime:
    def __init__(
        self,
        config: ProxyConfig,
        *,
        store: SessionStore | None,
        http_client: httpx.AsyncClient | None,
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        self.config = config
        self._store = store
        self._owns_store = store is None
        self._client = http_client
        self._owns_client = http_client is None
        self._transport = transport
        self._session_ready = False

    def get_store(self) -> tuple[SessionStore | None, str | None]:
        if self._store is None:
            try:
                self._store = SessionStore(self.config.db_path)
            except Exception as exc:
                return None, f"store_open:{type(exc).__name__}: {exc}"
        if not self._session_ready:
            try:
                self._store.ensure_session(
                    self.config.session_id,
                    upstream_url=self.config.upstream_url,
                )
                self._session_ready = True
            except Exception as exc:
                return self._store, f"ensure_session:{type(exc).__name__}: {exc}"
        return self._store, None

    def get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.config.timeout_seconds,
                transport=self._transport,
                follow_redirects=False,
            )
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._owns_store and self._store is not None:
            self._store.close()
            self._store = None


def create_proxy_app(
    config: ProxyConfig,
    *,
    store: SessionStore | None = None,
    http_client: httpx.AsyncClient | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Starlette:
    """Create a fail-open Starlette ASGI proxy forwarding traffic to *config.upstream_url*."""
    runtime = _ProxyRuntime(
        config,
        store=store,
        http_client=http_client,
        transport=transport,
    )

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        runtime.get_client()
        runtime.get_store()
        try:
            yield
        finally:
            await runtime.aclose()

    async def _persist_turn(
        *,
        endpoint: str,
        raw_body: bytes,
        normalized: NormalizedPayload | None,
        provider: ProviderFormat,
        model: str,
        ttft_ms: float | None,
        total_latency_ms: float,
        status_code: int,
        streamed: bool,
        telemetry: CacheTelemetry | None,
        proxy_errors: list[str],
        healed: bool = False,
        heal_actions: tuple[str, ...] = (),
    ) -> None:
        final_telemetry = telemetry
        if final_telemetry is None:
            try:
                final_telemetry = _fallback_telemetry(raw_body, normalized, model)
            except Exception as exc:
                proxy_errors.append(f"fallback_telemetry:{type(exc).__name__}: {exc}")
                final_telemetry = CacheTelemetry()

        active_store, store_init_err = runtime.get_store()
        if store_init_err is not None:
            proxy_errors.append(store_init_err)

        is_redacted = config.redact
        if is_redacted:
            try:
                stored_raw_json = redact_raw_request_json(provider, model)
                stored_normalized = (
                    redact_normalized_payload(normalized) if normalized is not None else None
                )
                stored_error = (
                    _sanitize_errors_for_redaction(proxy_errors) if proxy_errors else None
                )
            except Exception as exc:
                # Fail-closed on plaintext leakage: never persist raw text when --redact is on.
                stored_raw_json = redact_raw_request_json(provider, model)
                stored_normalized = None
                stored_error = f"redact_failed:{type(exc).__name__}"
        else:
            stored_raw_json = raw_body.decode("utf-8", errors="replace")
            stored_normalized = normalized
            stored_error = _redact_secret_query("; ".join(proxy_errors)) if proxy_errors else None

        turn = CapturedTurn(
            turn_id=uuid.uuid4().hex,
            session_id=config.session_id,
            seq_num=0,
            timestamp_utc=_utc_now_iso(),
            provider=provider,
            endpoint=endpoint,
            model=model,
            ttft_ms=ttft_ms,
            total_latency_ms=total_latency_ms,
            status_code=status_code,
            streamed=streamed,
            request_raw_json=stored_raw_json,
            normalized_payload=stored_normalized,
            telemetry=final_telemetry,
            proxy_error=stored_error,
            healed=healed,
            heal_actions=heal_actions,
            redacted=is_redacted,
        )

        stored_turn = turn
        if active_store is not None:
            try:
                stored_turn = await asyncio.to_thread(active_store.record_turn, turn)
            except Exception as exc:
                proxy_errors.append(f"record_turn:{type(exc).__name__}: {exc}")
                # Keep fail-open: never surface storage failures to the client.

        if config.on_turn_captured is not None:
            with suppress(Exception):
                config.on_turn_captured(stored_turn)

    async def proxy_endpoint(request: Request) -> Response:
        endpoint = request.url.path or "/"
        query = request.url.query
        stored_endpoint = _sanitize_endpoint_for_storage(endpoint, query)
        target_url = _build_target_url(config.upstream_url, endpoint, query)
        raw_body = await request.body()
        req_headers = _filter_headers(request.headers)
        is_post = request.method.upper() == "POST"

        normalized: NormalizedPayload | None = None
        provider = ProviderFormat.UNKNOWN
        model = ""
        proxy_errors: list[str] = []
        outbound_body = raw_body
        healed = False
        heal_actions: tuple[str, ...] = ()

        if is_post and (config.heal or config.heal_volatile_system or config.pin_cache_key):
            try:
                heal_res = heal_request_body(
                    raw_body,
                    endpoint=endpoint,
                    heal_volatile_system=config.heal_volatile_system,
                    pin_cache_key=config.pin_cache_key,
                )
                if heal_res.healed:
                    outbound_body = heal_res.body
                    healed = True
                heal_actions = heal_res.actions
            except Exception as exc:
                proxy_errors.append(f"heal:{type(exc).__name__}: {exc}")
                outbound_body = raw_body
                healed = False
                heal_actions = ()

        if is_post:
            try:
                normalized = parse_request_payload(outbound_body, endpoint=endpoint)
                provider = normalized.provider
                model = normalized.model
            except Exception as exc:
                proxy_errors.append(f"parse_request:{type(exc).__name__}: {exc}")
                try:
                    provider = detect_provider(endpoint)
                except Exception:
                    provider = ProviderFormat.UNKNOWN

        client = runtime.get_client()
        upstream_req = client.build_request(
            method=request.method,
            url=target_url,
            headers=req_headers,
            content=outbound_body if outbound_body else None,
        )

        start_perf = time.perf_counter()
        try:
            upstream_resp = await client.send(upstream_req, stream=True)
        except httpx.RequestError as exc:
            return JSONResponse(
                {"error": "upstream_unavailable", "detail": _redact_secret_query(str(exc))},
                status_code=502,
            )

        content_type = upstream_resp.headers.get("content-type", "")
        if _is_streaming_response(content_type):
            has_content_encoding = "content-encoding" in upstream_resp.headers
            resp_headers = _filter_headers(
                upstream_resp.headers,
                drop_content_encoding=has_content_encoding,
            )

            async def _stream_body() -> AsyncIterator[bytes]:
                accumulator: SSETelemetryAccumulator | None = None
                if is_post:
                    try:
                        accumulator = SSETelemetryAccumulator(provider)
                    except Exception as exc:
                        proxy_errors.append(f"sse_init:{type(exc).__name__}: {exc}")

                first_chunk_ms: float | None = None
                content_ttft_ms: float | None = None
                chunk_iter = (
                    upstream_resp.aiter_bytes()
                    if has_content_encoding
                    else upstream_resp.aiter_raw()
                )
                try:
                    async for chunk in chunk_iter:
                        if chunk:
                            elapsed_ms = (time.perf_counter() - start_perf) * 1000.0
                            if first_chunk_ms is None:
                                first_chunk_ms = elapsed_ms
                            if accumulator is not None:
                                try:
                                    if accumulator.feed(chunk) and content_ttft_ms is None:
                                        content_ttft_ms = elapsed_ms
                                except Exception as exc:
                                    proxy_errors.append(f"sse_feed:{type(exc).__name__}: {exc}")
                                    accumulator = None
                        yield chunk
                finally:
                    total_ms = (time.perf_counter() - start_perf) * 1000.0
                    await upstream_resp.aclose()
                    if is_post:
                        telemetry: CacheTelemetry | None = None
                        if accumulator is not None:
                            try:
                                telemetry = accumulator.finalize()
                            except Exception as exc:
                                proxy_errors.append(f"sse_finalize:{type(exc).__name__}: {exc}")
                        effective_ttft = (
                            content_ttft_ms if content_ttft_ms is not None else first_chunk_ms
                        )
                        await _persist_turn(
                            endpoint=stored_endpoint,
                            raw_body=outbound_body,
                            normalized=normalized,
                            provider=provider,
                            model=model,
                            ttft_ms=effective_ttft,
                            total_latency_ms=total_ms,
                            status_code=upstream_resp.status_code,
                            streamed=True,
                            telemetry=telemetry,
                            proxy_errors=proxy_errors,
                            healed=healed,
                            heal_actions=heal_actions,
                        )

            return StreamingResponse(
                _stream_body(),
                status_code=upstream_resp.status_code,
                headers=resp_headers,
            )

        # Non-streaming path: record header arrival as TTFT, then read full body.
        ttft_ms = (time.perf_counter() - start_perf) * 1000.0
        try:
            resp_body = await upstream_resp.aread()
        finally:
            total_ms = (time.perf_counter() - start_perf) * 1000.0
            await upstream_resp.aclose()

        if is_post:
            telemetry = None
            try:
                telemetry = extract_response_telemetry(resp_body, provider)
            except Exception as exc:
                proxy_errors.append(f"extract_telemetry:{type(exc).__name__}: {exc}")
            await _persist_turn(
                endpoint=stored_endpoint,
                raw_body=outbound_body,
                normalized=normalized,
                provider=provider,
                model=model,
                ttft_ms=ttft_ms,
                total_latency_ms=total_ms,
                status_code=upstream_resp.status_code,
                streamed=False,
                telemetry=telemetry,
                proxy_errors=proxy_errors,
                healed=healed,
                heal_actions=heal_actions,
            )

        resp_headers = _filter_headers(upstream_resp.headers, drop_content_encoding=True)
        return Response(
            content=resp_body,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
        )

    routes = [Route("/{path:path}", proxy_endpoint, methods=_ALL_METHODS)]
    return Starlette(routes=routes, lifespan=lifespan)


__all__ = ["ProxyConfig", "create_proxy_app"]
