"""Transparent async fail-open HTTP/SSE proxy with TTFT and cache telemetry."""

from __future__ import annotations

import asyncio
import re
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from kvseam.models import (
    CacheTelemetry,
    CapturedTurn,
    NormalizedPayload,
    ProviderFormat,
    SSETelemetryAccumulator,
    canonical_json,
    count_tokens,
    detect_provider,
    extract_response_telemetry,
    parse_request_payload,
    redact_normalized_payload,
    redact_raw_request_json,
)
from kvseam.proxy.config import ProxyConfig
from kvseam.proxy.healer import heal_request_body
from kvseam.store import SessionStore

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
_ALLOWED_UPSTREAM_SCHEMES = frozenset({"http", "https"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_UNQUOTE_ROUNDS = 5
_SENSITIVE_QUERY_PARAMS = frozenset(
    {
        "key",
        "api_key",
        "apikey",
        "token",
        "access_token",
        "auth",
        "secret",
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
    }
)
_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)([?&](?:"
    + "|".join(re.escape(k) for k in sorted(_SENSITIVE_QUERY_PARAMS, key=len, reverse=True))
    + r")=)([^&\s'\"]+)"
)
_ALL_QUERY_VALUE_RE = re.compile(r"([?&][^=&\s'\"]+=)([^&\s'\"]+)")
_URL_USERINFO_RE = re.compile(r"(?i)(https?://)([^/\s@'\"]+)@")


def sanitize_upstream_url(url: str, *, redact_all_query: bool = False) -> str:
    """Strip userinfo and redact sensitive (or all) query parameter values in *url*."""
    parts = urlsplit(url)
    safe_netloc = parts.netloc.rsplit("@", 1)[-1] if "@" in parts.netloc else parts.netloc
    safe_query = ""
    if parts.query:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        if pairs:
            sanitized = [
                (
                    k,
                    "REDACTED" if redact_all_query or k.lower() in _SENSITIVE_QUERY_PARAMS else v,
                )
                for k, v in pairs
            ]
            safe_query = urlencode(sanitized)
    safe_fragment = "" if redact_all_query else parts.fragment
    return urlunsplit((parts.scheme, safe_netloc, parts.path, safe_query, safe_fragment))


def _sanitize_endpoint_for_storage(path: str, query: str, *, redact_all: bool = False) -> str:
    if not query:
        return path
    pairs = parse_qsl(query, keep_blank_values=True)
    if not pairs:
        return path
    sanitized = [
        (k, "REDACTED" if redact_all or k.lower() in _SENSITIVE_QUERY_PARAMS else v)
        for k, v in pairs
    ]
    return f"{path}?{urlencode(sanitized)}"


def _redact_secret_text(text: str, *, redact_all_query: bool = False) -> str:
    cleaned = _URL_USERINFO_RE.sub(r"\1", text)
    if redact_all_query:
        return _ALL_QUERY_VALUE_RE.sub(r"\1REDACTED", cleaned)
    return _SENSITIVE_QUERY_RE.sub(r"\1REDACTED", cleaned)


def _sanitize_errors_for_redaction(errors: list[str]) -> str:
    sanitized: list[str] = []
    for entry in errors:
        parts = entry.split(":", 2)
        if len(parts) >= 2:
            sanitized.append(f"{parts[0]}:{parts[1]}")
        else:
            sanitized.append("internal_error")
    return "; ".join(sanitized)


def is_loopback_host(host: str) -> bool:
    """Return True when *host* refers to a local loopback interface."""
    normalized = host.strip().lower().strip("[]")
    return normalized in _LOOPBACK_HOSTS


def validate_upstream_url(upstream_url: str) -> httpx.URL:
    """Validate that *upstream_url* uses ``http`` or ``https`` and includes a host."""
    if not upstream_url or not upstream_url.strip():
        raise ValueError("Upstream URL must not be empty.")
    if any(ch in upstream_url for ch in ("\r", "\n", "\x00")):
        raise ValueError("Upstream URL contains forbidden control characters.")
    try:
        parsed = httpx.URL(upstream_url)
    except httpx.InvalidURL as exc:
        raise ValueError("Upstream URL is malformed.") from exc
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_UPSTREAM_SCHEMES:
        raise ValueError(
            f"Unsupported upstream URL scheme '{scheme or '<none>'}'; only http/https are allowed."
        )
    if not parsed.host:
        raise ValueError("Upstream URL must include a hostname.")
    return parsed


def _validate_request_path(scope: Mapping[str, Any]) -> str:
    """Validate ASGI ``path`` and ``raw_path`` against traversal and encoding tricks."""
    scope_path = str(scope.get("path") or "/")
    raw_path_obj = scope.get("raw_path")
    candidates: list[str] = [scope_path]
    if isinstance(raw_path_obj, (bytes, bytearray)) and raw_path_obj:
        candidates.append(bytes(raw_path_obj).decode("latin-1"))

    for candidate in candidates:
        curr = candidate
        for _ in range(_MAX_UNQUOTE_ROUNDS + 1):
            if any(ch in curr for ch in ("\x00", "\r", "\n")):
                raise ValueError("Request path contains forbidden control characters.")
            if "\\" in curr:
                raise ValueError("Request path contains forbidden backslash.")
            if ".." in curr:
                raise ValueError("Request path contains forbidden traversal sequence.")
            if curr.startswith("//"):
                raise ValueError("Request path must not start with '//'.")
            decoded = unquote(curr)
            if decoded == curr:
                break
            curr = decoded

    if not scope_path.startswith("/"):
        raise ValueError("Request path must start with '/'.")
    return scope_path


def _build_target_url(base_url: httpx.URL, path: str, query: str) -> httpx.URL:
    base_path = base_url.path.rstrip("/")
    req_path = path if path.startswith("/") else f"/{path}"
    if base_path.lower().endswith("/v1") and (req_path == "/v1" or req_path.startswith("/v1/")):
        req_path = req_path[3:] or "/"
    joined_path = f"{base_path}{req_path}"
    base_query = base_url.query.decode("ascii") if base_url.query else ""
    merged_query = f"{base_query}&{query}" if base_query and query else base_query or query

    target = base_url.copy_with(
        path=joined_path,
        query=merged_query.encode("ascii") if merged_query else b"",
    )
    target = httpx.URL(str(target))

    if (
        target.scheme != base_url.scheme
        or target.host != base_url.host
        or target.port != base_url.port
        or target.userinfo != base_url.userinfo
    ):
        raise ValueError("Target URL escapes upstream origin or prefix")

    if base_path:
        if not (target.path == base_path or target.path.startswith(f"{base_path}/")):
            raise ValueError("Target URL escapes upstream origin or prefix")
    elif not target.path.startswith("/"):
        raise ValueError("Target URL escapes upstream origin or prefix")

    return target


def _iter_header_items(headers: Any) -> list[tuple[str, str]]:
    multi = getattr(headers, "multi_items", None)
    if callable(multi):
        return [(str(k), str(v)) for k, v in multi()]
    if isinstance(headers, Mapping):
        return [(str(k), str(v)) for k, v in headers.items()]
    return [(str(k), str(v)) for k, v in headers]


def _filter_headers(
    headers: Any,
    *,
    drop_content_encoding: bool = False,
) -> list[tuple[str, str]]:
    items = _iter_header_items(headers)
    connection_tokens: set[str] = set()
    for key, value in items:
        if key.lower() == "connection" and value:
            connection_tokens.update(tok.strip().lower() for tok in value.split(",") if tok.strip())

    filtered: list[tuple[str, str]] = []
    for key, value in items:
        low = key.lower()
        if low in _HOP_BY_HOP_HEADERS or low in connection_tokens:
            continue
        if drop_content_encoding and low == "content-encoding":
            continue
        filtered.append((key, value))
    return filtered


def _apply_response_headers(response: Response, headers: Sequence[tuple[str, str]]) -> Response:
    for key, value in headers:
        response.headers.append(key, value)
    return response


def _is_streaming_response(content_type: str) -> bool:
    low = content_type.lower()
    return "text/event-stream" in low or "application/x-ndjson" in low


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_content_length(headers: Mapping[str, str]) -> int | None:
    raw = headers.get("content-length")
    if raw is None:
        return None
    try:
        parsed = int(raw.strip())
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _truncated_request_json(max_capture_bytes: int) -> str:
    return canonical_json(
        {
            "truncated": True,
            "reason": "max_capture_bytes_exceeded",
            "max_capture_bytes": max_capture_bytes,
        }
    )


async def _replay_chunks(
    prefix: list[bytes],
    first_extra: bytes,
    rest: AsyncIterator[bytes],
) -> AsyncIterator[bytes]:
    buffered = list(prefix)
    prefix.clear()
    for part in buffered:
        if part:
            yield part
    if first_extra:
        yield first_extra
    async for more in rest:
        if more:
            yield more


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
        self._store_lock = threading.Lock()
        self._background_tasks: set[asyncio.Task[Any]] = set()

    def track_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def shield_run(self, coro: Coroutine[Any, Any, Any]) -> None:
        task = self.track_task(coro)
        with suppress(asyncio.CancelledError):
            await asyncio.shield(task)

    async def shield_close(self, resp: httpx.Response) -> None:
        task = self.track_task(resp.aclose())
        with suppress(Exception, asyncio.CancelledError):
            await asyncio.shield(task)

    def get_store(self) -> tuple[SessionStore | None, str | None]:
        with self._store_lock:
            if self._store is None:
                try:
                    self._store = SessionStore(self.config.db_path)
                except Exception as exc:
                    return None, f"store_open:{type(exc).__name__}: {exc}"
            if not self._session_ready:
                try:
                    self._store.ensure_session(
                        self.config.session_id,
                        upstream_url=sanitize_upstream_url(
                            self.config.upstream_url,
                            redact_all_query=self.config.redact,
                        ),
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
        if self._background_tasks:
            pending = list(self._background_tasks)
            await asyncio.gather(*pending, return_exceptions=True)
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
        with self._store_lock:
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
    base_upstream_url = validate_upstream_url(config.upstream_url)
    if not is_loopback_host(config.host):
        print(
            f"WARNING: kvseam proxy binding to non-loopback host '{config.host}' "
            "exposes the proxy to the network. Prefer 127.0.0.1, localhost, or ::1.",
            file=sys.stderr,
        )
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
        request_truncated: bool = False,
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
            stored_raw_json = (
                _truncated_request_json(config.max_capture_bytes)
                if request_truncated
                else raw_body.decode("utf-8", errors="replace")
            )
            stored_normalized = normalized
            stored_error = _redact_secret_text("; ".join(proxy_errors)) if proxy_errors else None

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
                updated_error = (
                    _sanitize_errors_for_redaction(proxy_errors)
                    if is_redacted
                    else _redact_secret_text("; ".join(proxy_errors))
                )
                stored_turn = replace(turn, proxy_error=updated_error)
                # Keep fail-open: never surface storage failures to the client.

        if config.on_turn_captured is not None:
            with suppress(Exception):
                config.on_turn_captured(stored_turn)

    async def proxy_endpoint(request: Request) -> Response:
        try:
            endpoint = _validate_request_path(request.scope)
            query = request.url.query
            target_url = _build_target_url(base_upstream_url, endpoint, query)
        except ValueError:
            return JSONResponse(
                {
                    "error": "invalid_path",
                    "detail": "Request path rejected by proxy security checks.",
                },
                status_code=400,
            )
        stored_endpoint = _sanitize_endpoint_for_storage(endpoint, query, redact_all=config.redact)
        req_headers = _filter_headers(request.headers)
        is_post = request.method.upper() == "POST"
        max_capture = max(1, config.max_capture_bytes)

        normalized: NormalizedPayload | None = None
        provider = ProviderFormat.UNKNOWN
        model = ""
        proxy_errors: list[str] = []
        raw_body = b""
        outbound_body = b""
        outbound_content: bytes | AsyncIterator[bytes] | None = None
        request_truncated = False
        healed = False
        heal_actions: tuple[str, ...] = ()

        req_content_length = _parse_content_length(request.headers)
        if req_content_length is not None and req_content_length > max_capture:
            request_truncated = True
            proxy_errors.append(
                f"request_too_large:CaptureLimitExceeded: exceeded max_capture_bytes={max_capture}"
            )
            outbound_content = request.stream()
        else:
            req_chunks: list[bytes] = []
            req_total = 0
            req_stream = request.stream()
            async for chunk in req_stream:
                if not chunk:
                    continue
                if req_total + len(chunk) > max_capture:
                    request_truncated = True
                    proxy_errors.append(
                        "request_too_large:CaptureLimitExceeded: "
                        f"exceeded max_capture_bytes={max_capture}"
                    )
                    outbound_content = _replay_chunks(req_chunks, chunk, req_stream)
                    break
                req_chunks.append(chunk)
                req_total += len(chunk)
            if not request_truncated:
                raw_body = b"".join(req_chunks)
                outbound_body = raw_body

        if request_truncated:
            with suppress(Exception):
                provider = detect_provider(endpoint)
        else:
            if is_post and (config.heal or config.heal_volatile_system or config.pin_cache_key):
                try:
                    heal_res = heal_request_body(
                        raw_body,
                        endpoint=endpoint,
                        heal_tools=config.heal,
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
            outbound_content = outbound_body if outbound_body else None

        client = runtime.get_client()
        upstream_req = client.build_request(
            method=request.method,
            url=target_url,
            headers=req_headers,
            content=outbound_content,
        )

        start_perf = time.perf_counter()
        try:
            upstream_resp = await client.send(upstream_req, stream=True)
        except httpx.RequestError as exc:
            return JSONResponse(
                {
                    "error": "upstream_unavailable",
                    "detail": _redact_secret_text(str(exc), redact_all_query=config.redact),
                },
                status_code=502,
            )

        def _make_passthrough_stream(
            chunk_iter: AsyncIterator[bytes],
            *,
            streamed_flag: bool,
            capture_sse: bool,
        ) -> AsyncIterator[bytes]:
            async def _stream_body() -> AsyncIterator[bytes]:
                accumulator: SSETelemetryAccumulator | None = None
                if capture_sse and is_post:
                    try:
                        accumulator = SSETelemetryAccumulator(provider)
                    except Exception as exc:
                        proxy_errors.append(f"sse_init:{type(exc).__name__}: {exc}")

                first_chunk_ms: float | None = None
                content_ttft_ms: float | None = None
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
                except httpx.TimeoutException as exc:
                    proxy_errors.append(f"stream_timeout:{type(exc).__name__}: {exc}")
                    raise
                except (httpx.StreamError, httpx.TransportError) as exc:
                    proxy_errors.append(f"stream_error:{type(exc).__name__}: {exc}")
                    raise
                except asyncio.CancelledError:
                    proxy_errors.append(
                        "stream_cancelled:CancelledError: stream cancelled before completion"
                    )
                    raise
                except GeneratorExit:
                    proxy_errors.append(
                        "stream_cancelled:GeneratorExit: consumer closed stream early"
                    )
                    raise
                finally:
                    total_ms = (time.perf_counter() - start_perf) * 1000.0
                    await runtime.shield_close(upstream_resp)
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
                        await runtime.shield_run(
                            _persist_turn(
                                endpoint=stored_endpoint,
                                raw_body=outbound_body,
                                normalized=normalized,
                                provider=provider,
                                model=model,
                                ttft_ms=effective_ttft,
                                total_latency_ms=total_ms,
                                status_code=upstream_resp.status_code,
                                streamed=streamed_flag,
                                telemetry=telemetry,
                                proxy_errors=proxy_errors,
                                healed=healed,
                                heal_actions=heal_actions,
                                request_truncated=request_truncated,
                            )
                        )

            return _stream_body()

        content_type = upstream_resp.headers.get("content-type", "")
        if _is_streaming_response(content_type):
            has_content_encoding = "content-encoding" in upstream_resp.headers
            resp_headers = _filter_headers(
                upstream_resp.headers,
                drop_content_encoding=has_content_encoding,
            )
            chunk_iter = (
                upstream_resp.aiter_bytes() if has_content_encoding else upstream_resp.aiter_raw()
            )
            return _apply_response_headers(
                StreamingResponse(
                    _make_passthrough_stream(chunk_iter, streamed_flag=True, capture_sse=True),
                    status_code=upstream_resp.status_code,
                ),
                resp_headers,
            )

        # Non-streaming path: enforce response capture cap and decompression bomb guard.
        ttft_ms = (time.perf_counter() - start_perf) * 1000.0
        resp_content_length = _parse_content_length(upstream_resp.headers)
        if resp_content_length is not None and resp_content_length > max_capture:
            proxy_errors.append(
                f"response_too_large:CaptureLimitExceeded: exceeded max_capture_bytes={max_capture}"
            )
            use_bytes = upstream_resp.is_stream_consumed
            resp_headers = _filter_headers(upstream_resp.headers, drop_content_encoding=use_bytes)
            oversized_iter = upstream_resp.aiter_bytes() if use_bytes else upstream_resp.aiter_raw()
            return _apply_response_headers(
                StreamingResponse(
                    _make_passthrough_stream(
                        oversized_iter,
                        streamed_flag=False,
                        capture_sse=False,
                    ),
                    status_code=upstream_resp.status_code,
                ),
                resp_headers,
            )

        resp_chunks: list[bytes] = []
        resp_len = 0
        resp_iter = upstream_resp.aiter_bytes(chunk_size=min(65536, max(1024, max_capture)))
        try:
            async for chunk in resp_iter:
                if not chunk:
                    continue
                if resp_len + len(chunk) > max_capture:
                    proxy_errors.append(
                        "response_too_large:CaptureLimitExceeded: "
                        f"exceeded max_capture_bytes={max_capture}"
                    )
                    resp_headers = _filter_headers(
                        upstream_resp.headers, drop_content_encoding=True
                    )
                    return _apply_response_headers(
                        StreamingResponse(
                            _make_passthrough_stream(
                                _replay_chunks(resp_chunks, chunk, resp_iter),
                                streamed_flag=False,
                                capture_sse=False,
                            ),
                            status_code=upstream_resp.status_code,
                        ),
                        resp_headers,
                    )
                resp_chunks.append(chunk)
                resp_len += len(chunk)
        except httpx.TimeoutException as exc:
            total_ms = (time.perf_counter() - start_perf) * 1000.0
            proxy_errors.append(f"stream_timeout:{type(exc).__name__}: {exc}")
            await runtime.shield_close(upstream_resp)
            if is_post:
                await runtime.shield_run(
                    _persist_turn(
                        endpoint=stored_endpoint,
                        raw_body=outbound_body,
                        normalized=normalized,
                        provider=provider,
                        model=model,
                        ttft_ms=ttft_ms,
                        total_latency_ms=total_ms,
                        status_code=upstream_resp.status_code,
                        streamed=False,
                        telemetry=None,
                        proxy_errors=proxy_errors,
                        healed=healed,
                        heal_actions=heal_actions,
                        request_truncated=request_truncated,
                    )
                )
            return JSONResponse(
                {
                    "error": "upstream_unavailable",
                    "detail": _redact_secret_text(str(exc), redact_all_query=config.redact),
                },
                status_code=502,
            )
        except (httpx.StreamError, httpx.TransportError) as exc:
            total_ms = (time.perf_counter() - start_perf) * 1000.0
            proxy_errors.append(f"stream_error:{type(exc).__name__}: {exc}")
            await runtime.shield_close(upstream_resp)
            if is_post:
                await runtime.shield_run(
                    _persist_turn(
                        endpoint=stored_endpoint,
                        raw_body=outbound_body,
                        normalized=normalized,
                        provider=provider,
                        model=model,
                        ttft_ms=ttft_ms,
                        total_latency_ms=total_ms,
                        status_code=upstream_resp.status_code,
                        streamed=False,
                        telemetry=None,
                        proxy_errors=proxy_errors,
                        healed=healed,
                        heal_actions=heal_actions,
                        request_truncated=request_truncated,
                    )
                )
            return JSONResponse(
                {
                    "error": "upstream_unavailable",
                    "detail": _redact_secret_text(str(exc), redact_all_query=config.redact),
                },
                status_code=502,
            )
        except asyncio.CancelledError:
            total_ms = (time.perf_counter() - start_perf) * 1000.0
            proxy_errors.append(
                "stream_cancelled:CancelledError: response cancelled before completion"
            )
            await runtime.shield_close(upstream_resp)
            if is_post:
                await runtime.shield_run(
                    _persist_turn(
                        endpoint=stored_endpoint,
                        raw_body=outbound_body,
                        normalized=normalized,
                        provider=provider,
                        model=model,
                        ttft_ms=ttft_ms,
                        total_latency_ms=total_ms,
                        status_code=upstream_resp.status_code,
                        streamed=False,
                        telemetry=None,
                        proxy_errors=proxy_errors,
                        healed=healed,
                        heal_actions=heal_actions,
                        request_truncated=request_truncated,
                    )
                )
            raise

        total_ms = (time.perf_counter() - start_perf) * 1000.0
        await runtime.shield_close(upstream_resp)
        resp_body = b"".join(resp_chunks)

        if is_post:
            telemetry = None
            try:
                telemetry = extract_response_telemetry(resp_body, provider)
            except Exception as exc:
                proxy_errors.append(f"extract_telemetry:{type(exc).__name__}: {exc}")
            await runtime.shield_run(
                _persist_turn(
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
                    request_truncated=request_truncated,
                )
            )

        resp_headers = _filter_headers(upstream_resp.headers, drop_content_encoding=True)
        return _apply_response_headers(
            Response(
                content=resp_body,
                status_code=upstream_resp.status_code,
            ),
            resp_headers,
        )

    routes = [Route("/{path:path}", proxy_endpoint, methods=_ALL_METHODS)]
    return Starlette(routes=routes, lifespan=lifespan)


__all__ = [
    "ProxyConfig",
    "create_proxy_app",
    "is_loopback_host",
    "sanitize_upstream_url",
    "validate_upstream_url",
]
