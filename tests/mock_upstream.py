"""Reusable ASGI mock upstream simulating fixed-block KV-cache with LRU eviction."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from kvseam.models import NormalizedPayload, parse_request_payload, sha256_hex

_TOKEN_RE = re.compile(r"\S+")


def _tokenize_payload(payload: NormalizedPayload) -> list[str]:
    parts: list[str] = []
    for block in payload.system_blocks:
        parts.append(block.text)
    for tool in payload.tools:
        parts.append(tool.name)
        if tool.description:
            parts.append(tool.description)
        parts.append(tool.parameters_canonical_json)
    for msg in payload.messages:
        parts.append(msg.role)
        parts.append(msg.content)
    return _TOKEN_RE.findall(" ".join(parts))


@dataclass(frozen=True, slots=True)
class KVCacheResult:
    """Result of evaluating a request's token prefix against the mock KV-cache."""

    prompt_tokens: int
    cached_tokens: int
    cache_creation_tokens: int
    uncached_tail_tokens: int
    matched_blocks: int
    total_blocks: int


class MockKVCacheEngine:
    """Prefix-chained fixed-block KV-cache simulator with real LRU eviction."""

    def __init__(
        self,
        block_size: int = 16,
        max_blocks: int = 64,
        *,
        clock: Callable[[], float] | None = None,
        ttl_seconds: float | None = None,
    ) -> None:
        if block_size <= 0:
            raise ValueError("block_size must be positive")
        if max_blocks <= 0:
            raise ValueError("max_blocks must be positive")
        self.block_size = block_size
        self.max_blocks = max_blocks
        self._clock = clock or time.monotonic
        self.ttl_seconds = ttl_seconds
        self._cache: OrderedDict[str, float] = OrderedDict()

    @property
    def cached_block_count(self) -> int:
        return len(self._cache)

    def _evict_expired(self, now: float) -> None:
        if self.ttl_seconds is None:
            return
        expired = [k for k, last_ts in self._cache.items() if (now - last_ts) > self.ttl_seconds]
        for key in expired:
            del self._cache[key]

    def evaluate(self, tokens: list[str]) -> KVCacheResult:
        now = self._clock()
        self._evict_expired(now)
        num_full_blocks = len(tokens) // self.block_size
        hashes: list[str] = []
        prev_hash = "GENESIS"
        for block_idx in range(num_full_blocks):
            start = block_idx * self.block_size
            block_slice = tokens[start : start + self.block_size]
            prev_hash = sha256_hex(f"{prev_hash}|{' '.join(block_slice)}")
            hashes.append(prev_hash)

        matched_blocks = 0
        for digest in hashes:
            if digest in self._cache:
                self._cache[digest] = now
                self._cache.move_to_end(digest)
                matched_blocks += 1
            else:
                break

        for digest in hashes[matched_blocks:]:
            self._cache[digest] = now
            self._cache.move_to_end(digest)
            while len(self._cache) > self.max_blocks:
                self._cache.popitem(last=False)

        cached_tokens = matched_blocks * self.block_size
        creation_tokens = (num_full_blocks - matched_blocks) * self.block_size
        uncached_tail = len(tokens) - (num_full_blocks * self.block_size)
        return KVCacheResult(
            prompt_tokens=len(tokens),
            cached_tokens=cached_tokens,
            cache_creation_tokens=creation_tokens,
            uncached_tail_tokens=uncached_tail,
            matched_blocks=matched_blocks,
            total_blocks=num_full_blocks,
        )


@dataclass(slots=True)
class CapturedMockRequest:
    """Raw request captured by the mock upstream for test assertions."""

    path: str
    headers: dict[str, str]
    body: bytes


@dataclass(slots=True)
class MockUpstreamState:
    """Observable state of the mock KV-cache upstream."""

    engine: MockKVCacheEngine
    requests: list[CapturedMockRequest] = field(default_factory=list)


def _sse_event(data_obj: dict[str, object], event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event is not None else ""
    return f"{prefix}data: {json.dumps(data_obj, separators=(',', ':'))}\n\n".encode()


def create_mock_upstream(
    *,
    block_size: int = 16,
    max_blocks: int = 64,
    first_chunk_delay_ms: float = 0.0,
    inter_chunk_delay_ms: float = 0.0,
    clock: Callable[[], float] | None = None,
    ttl_seconds: float | None = None,
) -> tuple[Starlette, MockUpstreamState]:
    """Create a reusable mock ASGI server for OpenAI, Anthropic, Ollama, and Gemini."""
    state = MockUpstreamState(
        engine=MockKVCacheEngine(
            block_size=block_size,
            max_blocks=max_blocks,
            clock=clock,
            ttl_seconds=ttl_seconds,
        )
    )

    async def _sleep_ms(ms: float) -> None:
        if ms > 0:
            await asyncio.sleep(ms / 1000.0)

    def _safe_parse_json(raw: bytes) -> dict[str, object]:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return obj if isinstance(obj, dict) else {}

    async def openai_chat(request: Request) -> Response:
        raw = await request.body()
        headers_low = {k.lower(): v for k, v in request.headers.items()}
        state.requests.append(
            CapturedMockRequest(path=request.url.path, headers=headers_low, body=raw)
        )
        body_obj = _safe_parse_json(raw)
        stream = bool(body_obj.get("stream", False))
        model = str(body_obj.get("model", "gpt-4o-mini"))
        mock_format = headers_low.get("x-mock-format", "openai").lower()

        norm = parse_request_payload(raw, endpoint=request.url.path)
        kv = state.engine.evaluate(_tokenize_payload(norm))
        completion_tokens = 3

        if mock_format == "llamacpp":
            telemetry_obj: dict[str, object] = {
                "timings": {
                    "cache_n": kv.cached_tokens,
                    "prompt_n": kv.prompt_tokens - kv.cached_tokens,
                    "predicted_n": completion_tokens,
                }
            }
        else:
            telemetry_obj = {
                "usage": {
                    "prompt_tokens": kv.prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": kv.prompt_tokens + completion_tokens,
                    "prompt_tokens_details": {"cached_tokens": kv.cached_tokens},
                }
            }

        if not stream:
            await _sleep_ms(first_chunk_delay_ms)
            payload: dict[str, object] = {
                "id": "chatcmpl-mock-1",
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello from mock"},
                        "finish_reason": "stop",
                    }
                ],
                **telemetry_obj,
            }
            return JSONResponse(payload)

        async def _openai_stream() -> AsyncIterator[bytes]:
            yield _sse_event(
                {
                    "id": "chatcmpl-mock-1",
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}}],
                }
            )
            await _sleep_ms(first_chunk_delay_ms)
            for token_text in ("Hello ", "from ", "mock"):
                yield _sse_event(
                    {
                        "id": "chatcmpl-mock-1",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": token_text}}],
                    }
                )
                await _sleep_ms(inter_chunk_delay_ms)
            yield _sse_event(
                {
                    "id": "chatcmpl-mock-1",
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [],
                    **telemetry_obj,
                }
            )
            yield b"data: [DONE]\n\n"

        return StreamingResponse(_openai_stream(), media_type="text/event-stream")

    async def anthropic_messages(request: Request) -> Response:
        raw = await request.body()
        headers_low = {k.lower(): v for k, v in request.headers.items()}
        state.requests.append(
            CapturedMockRequest(path=request.url.path, headers=headers_low, body=raw)
        )
        body_obj = _safe_parse_json(raw)
        stream = bool(body_obj.get("stream", False))
        model = str(body_obj.get("model", "claude-3-5-sonnet-20241022"))

        norm = parse_request_payload(raw, endpoint=request.url.path)
        kv = state.engine.evaluate(_tokenize_payload(norm))
        output_tokens = 4

        if not stream:
            await _sleep_ms(first_chunk_delay_ms)
            return JSONResponse(
                {
                    "id": "msg_mock_1",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [{"type": "text", "text": "Hello from Anthropic mock"}],
                    "usage": {
                        "input_tokens": kv.uncached_tail_tokens,
                        "cache_read_input_tokens": kv.cached_tokens,
                        "cache_creation_input_tokens": kv.cache_creation_tokens,
                        "output_tokens": output_tokens,
                    },
                }
            )

        async def _anthropic_stream() -> AsyncIterator[bytes]:
            yield _sse_event(
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_mock_1",
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "usage": {
                            "input_tokens": kv.uncached_tail_tokens,
                            "cache_read_input_tokens": kv.cached_tokens,
                            "cache_creation_input_tokens": kv.cache_creation_tokens,
                            "output_tokens": 1,
                        },
                    },
                },
                event="message_start",
            )
            yield _sse_event(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                event="content_block_start",
            )
            await _sleep_ms(first_chunk_delay_ms)
            for piece in ("Hello ", "Anthropic"):
                yield _sse_event(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": piece},
                    },
                    event="content_block_delta",
                )
                await _sleep_ms(inter_chunk_delay_ms)
            yield _sse_event(
                {"type": "content_block_stop", "index": 0},
                event="content_block_stop",
            )
            yield _sse_event(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": output_tokens},
                },
                event="message_delta",
            )
            yield _sse_event({"type": "message_stop"}, event="message_stop")

        return StreamingResponse(_anthropic_stream(), media_type="text/event-stream")

    async def ollama_chat(request: Request) -> Response:
        raw = await request.body()
        headers_low = {k.lower(): v for k, v in request.headers.items()}
        state.requests.append(
            CapturedMockRequest(path=request.url.path, headers=headers_low, body=raw)
        )
        body_obj = _safe_parse_json(raw)
        stream = bool(body_obj.get("stream", False))
        model = str(body_obj.get("model", "llama3.1:8b"))
        load_ms_raw = headers_low.get("x-mock-load-ms", "15")
        try:
            load_ms = max(0.0, float(load_ms_raw))
        except ValueError:
            load_ms = 15.0

        norm = parse_request_payload(raw, endpoint=request.url.path)
        kv = state.engine.evaluate(_tokenize_payload(norm))
        eval_count = 4
        load_ns = int(load_ms * 1_000_000.0)
        prompt_eval_ns = int(max(1.0, (kv.prompt_tokens - kv.cached_tokens) * 0.5) * 1_000_000.0)

        if not stream:
            await _sleep_ms(first_chunk_delay_ms)
            return JSONResponse(
                {
                    "model": model,
                    "message": {"role": "assistant", "content": "Hello from Ollama mock"},
                    "done": True,
                    "prompt_eval_count": kv.prompt_tokens,
                    "prompt_eval_cached_count": kv.cached_tokens,
                    "eval_count": eval_count,
                    "load_duration": load_ns,
                    "prompt_eval_duration": prompt_eval_ns,
                }
            )

        async def _ollama_stream() -> AsyncIterator[bytes]:
            await _sleep_ms(first_chunk_delay_ms)
            for piece in ("Hello ", "Ollama"):
                chunk = {
                    "model": model,
                    "message": {"role": "assistant", "content": piece},
                    "done": False,
                }
                yield (json.dumps(chunk, separators=(",", ":")) + "\n").encode()
                await _sleep_ms(inter_chunk_delay_ms)
            final = {
                "model": model,
                "message": {"role": "assistant", "content": ""},
                "done": True,
                "prompt_eval_count": kv.prompt_tokens,
                "prompt_eval_cached_count": kv.cached_tokens,
                "eval_count": eval_count,
                "load_duration": load_ns,
                "prompt_eval_duration": prompt_eval_ns,
            }
            yield (json.dumps(final, separators=(",", ":")) + "\n").encode()

        return StreamingResponse(_ollama_stream(), media_type="application/x-ndjson")

    async def gemini_generate(request: Request) -> Response:
        raw = await request.body()
        headers_low = {k.lower(): v for k, v in request.headers.items()}
        full_path = (
            f"{request.url.path}?{request.url.query}" if request.url.query else request.url.path
        )
        state.requests.append(CapturedMockRequest(path=full_path, headers=headers_low, body=raw))
        is_stream = request.url.path.lower().endswith(":streamgeneratecontent")
        norm = parse_request_payload(raw, endpoint=request.url.path)
        kv = state.engine.evaluate(_tokenize_payload(norm))
        usage_meta = {
            "promptTokenCount": kv.prompt_tokens,
            "cachedContentTokenCount": kv.cached_tokens,
            "candidatesTokenCount": 4,
            "totalTokenCount": kv.prompt_tokens + 4,
        }

        if not is_stream:
            await _sleep_ms(first_chunk_delay_ms)
            return JSONResponse(
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [{"text": "Hello from Gemini mock"}],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": usage_meta,
                }
            )

        async def _gemini_stream() -> AsyncIterator[bytes]:
            await _sleep_ms(first_chunk_delay_ms)
            for piece in ("Hello ", "Gemini"):
                yield _sse_event(
                    {
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": [{"text": piece}]},
                            }
                        ]
                    }
                )
                await _sleep_ms(inter_chunk_delay_ms)
            yield _sse_event(
                {
                    "candidates": [
                        {
                            "content": {"role": "model", "parts": [{"text": "!"}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": usage_meta,
                }
            )

        return StreamingResponse(_gemini_stream(), media_type="text/event-stream")

    app = Starlette(
        routes=[
            Route("/v1/chat/completions", openai_chat, methods=["POST"]),
            Route("/v1/messages", anthropic_messages, methods=["POST"]),
            Route("/api/chat", ollama_chat, methods=["POST"]),
            Route("/v1beta/models/{model_action:path}", gemini_generate, methods=["POST"]),
        ]
    )
    return app, state
