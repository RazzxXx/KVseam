"""Core immutable domain models for KVSeam."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class ProviderFormat(StrEnum):
    """Supported LLM HTTP/SSE API payload formats."""

    OPENAI_CHAT = "openai_chat"
    OPENAI_RESPONSES = "openai_responses"
    ANTHROPIC_MESSAGES = "anthropic_messages"
    OLLAMA_CHAT = "ollama_chat"
    GEMINI_GENERATE = "gemini_generate"
    UNKNOWN = "unknown"


class TokenCountMode(StrEnum):
    """Origin of a reported token count (exact vs backend vs heuristic)."""

    EXACT_TIKTOKEN = "exact_tiktoken"
    BACKEND_REPORTED = "backend_reported"
    ESTIMATED_CHAR_HEURISTIC = "estimated_char_heuristic"


class RootCauseCode(StrEnum):
    """Deterministic KV-cache invalidation root-cause codes."""

    VOLATILE_SYSTEM_FIELD = "volatile_system_field"
    SYSTEM_PROMPT_SWAP = "system_prompt_swap"
    TOOL_ORDER_DRIFT = "tool_order_drift"
    TOOL_SCHEMA_MUTATION = "tool_schema_mutation"
    HISTORY_PREFIX_SHIFT = "history_prefix_shift"
    INTERLEAVED_REQUEST_EVICTION = "interleaved_request_eviction"
    MODEL_UNLOADED_EVICTION = "model_unloaded_eviction"
    RUNNER_OPTIONS_DRIFT = "runner_options_drift"
    CACHE_TTL_EXPIRED = "cache_ttl_expired"
    BREAKPOINT_MISCONFIGURED = "breakpoint_misconfigured"
    MODEL_SWITCH = "model_switch"
    PARALLEL_COLD_RACE = "parallel_cold_race"
    SERVER_EVICTION_SUSPECTED = "server_eviction_suspected"
    NONE = "none"


def canonical_json(obj: Any) -> str:
    """Serialize *obj* to deterministic compact JSON (keys sorted)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def wire_json(obj: Any) -> str:
    """Serialize *obj* to compact JSON preserving wire key order."""
    return json.dumps(obj, sort_keys=False, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: bytes | str) -> str:
    """Return the lowercase SHA-256 hex digest of *data*."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class SystemBlock:
    """Normalized system/developer prompt block."""

    index: int
    text: str
    cache_control: str | None = None
    sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "text": self.text,
            "cache_control": self.cache_control,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SystemBlock:
        return cls(
            index=int(data["index"]),
            text=str(data["text"]),
            cache_control=None if data.get("cache_control") is None else str(data["cache_control"]),
            sha256=str(data.get("sha256", "")),
        )


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Normalized tool definition preserving declaration order and wire key order."""

    name: str
    index: int
    description: str
    parameters_canonical_json: str
    schema_hash: str
    parameters_raw_json: str = ""
    raw_schema_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "index": self.index,
            "description": self.description,
            "parameters_canonical_json": self.parameters_canonical_json,
            "schema_hash": self.schema_hash,
            "parameters_raw_json": self.parameters_raw_json,
            "raw_schema_hash": self.raw_schema_hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolSpec:
        params_canonical = str(data.get("parameters_canonical_json", "{}"))
        schema_hash = str(data.get("schema_hash", ""))
        params_raw = str(data.get("parameters_raw_json") or params_canonical)
        raw_schema_hash = str(data.get("raw_schema_hash") or schema_hash)
        return cls(
            name=str(data["name"]),
            index=int(data["index"]),
            description=str(data.get("description", "")),
            parameters_canonical_json=params_canonical,
            schema_hash=schema_hash,
            parameters_raw_json=params_raw,
            raw_schema_hash=raw_schema_hash,
        )


ToolSnapshot = ToolSpec


@dataclass(frozen=True, slots=True)
class NormalizedMessage:
    """Normalized conversation message in sequence order."""

    index: int
    role: str
    content: str
    content_hash: str
    name: str | None = None
    tool_call_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "role": self.role,
            "content": self.content,
            "content_hash": self.content_hash,
            "name": self.name,
            "tool_call_id": self.tool_call_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NormalizedMessage:
        return cls(
            index=int(data["index"]),
            role=str(data["role"]),
            content=str(data["content"]),
            content_hash=str(data.get("content_hash", "")),
            name=None if data.get("name") is None else str(data["name"]),
            tool_call_id=None if data.get("tool_call_id") is None else str(data["tool_call_id"]),
        )


@dataclass(frozen=True, slots=True)
class CacheBreakpoint:
    """Explicit prompt-cache breakpoint metadata (e.g. Anthropic cache_control)."""

    location: str
    cache_type: str = "ephemeral"
    ttl: str = "5m"

    def to_dict(self) -> dict[str, Any]:
        return {
            "location": self.location,
            "cache_type": self.cache_type,
            "ttl": self.ttl,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CacheBreakpoint:
        return cls(
            location=str(data["location"]),
            cache_type=str(data.get("cache_type", "ephemeral")),
            ttl=str(data.get("ttl", "5m")),
        )


@dataclass(frozen=True, slots=True)
class NormalizedPayload:
    """Deterministic prefix-oriented representation of an LLM request payload."""

    provider: ProviderFormat
    model: str
    system_blocks: tuple[SystemBlock, ...]
    tools: tuple[ToolSpec, ...]
    messages: tuple[NormalizedMessage, ...]
    raw_prefix_bytes: bytes
    prefix_hash: str
    parse_warnings: tuple[str, ...] = ()
    runtime_options: tuple[tuple[str, str], ...] = ()
    has_cache_control: bool = False
    cache_breakpoints: tuple[CacheBreakpoint, ...] = ()
    uncached_trailing_tool_results: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider.value,
            "model": self.model,
            "system_blocks": [block.to_dict() for block in self.system_blocks],
            "tools": [tool.to_dict() for tool in self.tools],
            "messages": [msg.to_dict() for msg in self.messages],
            "raw_prefix_b64": base64.b64encode(self.raw_prefix_bytes).decode("ascii"),
            "prefix_hash": self.prefix_hash,
            "parse_warnings": list(self.parse_warnings),
            "runtime_options": dict(self.runtime_options),
            "has_cache_control": self.has_cache_control,
            "cache_breakpoints": [bp.to_dict() for bp in self.cache_breakpoints],
            "uncached_trailing_tool_results": self.uncached_trailing_tool_results,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NormalizedPayload:
        raw_b64 = data.get("raw_prefix_b64", "")
        raw_bytes = base64.b64decode(raw_b64.encode("ascii")) if raw_b64 else b""
        opts_raw = data.get("runtime_options")
        runtime_options: tuple[tuple[str, str], ...] = ()
        if isinstance(opts_raw, dict):
            runtime_options = tuple(sorted((str(k), str(v)) for k, v in opts_raw.items()))
        bps_raw = data.get("cache_breakpoints", ())
        cache_breakpoints = (
            tuple(CacheBreakpoint.from_dict(bp) for bp in bps_raw if isinstance(bp, dict))
            if isinstance(bps_raw, (list, tuple))
            else ()
        )
        return cls(
            provider=ProviderFormat(str(data.get("provider", ProviderFormat.UNKNOWN.value))),
            model=str(data.get("model", "")),
            system_blocks=tuple(SystemBlock.from_dict(b) for b in data.get("system_blocks", ())),
            tools=tuple(ToolSpec.from_dict(t) for t in data.get("tools", ())),
            messages=tuple(NormalizedMessage.from_dict(m) for m in data.get("messages", ())),
            raw_prefix_bytes=raw_bytes,
            prefix_hash=str(data.get("prefix_hash", "")),
            parse_warnings=tuple(str(w) for w in data.get("parse_warnings", ())),
            runtime_options=runtime_options,
            has_cache_control=bool(data.get("has_cache_control", False)),
            cache_breakpoints=cache_breakpoints,
            uncached_trailing_tool_results=int(data.get("uncached_trailing_tool_results", 0)),
        )


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    return int(value)


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    return float(value)


@dataclass(frozen=True, slots=True)
class CacheTelemetry:
    """Token and KV-cache usage telemetry with explicit counting provenance."""

    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    cache_creation_tokens: int | None = None
    completion_tokens: int | None = None
    token_count_mode: TokenCountMode = TokenCountMode.ESTIMATED_CHAR_HEURISTIC
    raw_usage_json: str | None = None
    load_duration_ms: float | None = None
    prompt_eval_duration_ms: float | None = None
    cache_creation_5m_tokens: int | None = None
    cache_creation_1h_tokens: int | None = None

    @property
    def cache_hit_ratio(self) -> float | None:
        if self.cached_tokens is None or self.prompt_tokens is None or self.prompt_tokens <= 0:
            return None
        return self.cached_tokens / self.prompt_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "completion_tokens": self.completion_tokens,
            "token_count_mode": self.token_count_mode.value,
            "raw_usage_json": self.raw_usage_json,
            "load_duration_ms": self.load_duration_ms,
            "prompt_eval_duration_ms": self.prompt_eval_duration_ms,
            "cache_creation_5m_tokens": self.cache_creation_5m_tokens,
            "cache_creation_1h_tokens": self.cache_creation_1h_tokens,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CacheTelemetry:
        mode_raw = data.get("token_count_mode", TokenCountMode.ESTIMATED_CHAR_HEURISTIC.value)
        raw_usage = data.get("raw_usage_json")
        return cls(
            prompt_tokens=_opt_int(data.get("prompt_tokens")),
            cached_tokens=_opt_int(data.get("cached_tokens")),
            cache_creation_tokens=_opt_int(data.get("cache_creation_tokens")),
            completion_tokens=_opt_int(data.get("completion_tokens")),
            token_count_mode=TokenCountMode(str(mode_raw)),
            raw_usage_json=None if raw_usage is None else str(raw_usage),
            load_duration_ms=_opt_float(data.get("load_duration_ms")),
            prompt_eval_duration_ms=_opt_float(data.get("prompt_eval_duration_ms")),
            cache_creation_5m_tokens=_opt_int(data.get("cache_creation_5m_tokens")),
            cache_creation_1h_tokens=_opt_int(data.get("cache_creation_1h_tokens")),
        )


@dataclass(frozen=True, slots=True)
class CapturedTurn:
    """Single captured HTTP/SSE request-response turn in a session."""

    turn_id: str
    session_id: str
    seq_num: int
    timestamp_utc: str
    provider: ProviderFormat
    endpoint: str
    model: str
    ttft_ms: float | None
    total_latency_ms: float
    status_code: int
    streamed: bool
    request_raw_json: str
    normalized_payload: NormalizedPayload | None
    telemetry: CacheTelemetry
    proxy_error: str | None = None
    healed: bool = False
    heal_actions: tuple[str, ...] = ()
    redacted: bool = False

    def to_dict(self) -> dict[str, Any]:
        norm_dict = None if self.normalized_payload is None else self.normalized_payload.to_dict()
        return {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "seq_num": self.seq_num,
            "timestamp_utc": self.timestamp_utc,
            "provider": self.provider.value,
            "endpoint": self.endpoint,
            "model": self.model,
            "ttft_ms": self.ttft_ms,
            "total_latency_ms": self.total_latency_ms,
            "status_code": self.status_code,
            "streamed": self.streamed,
            "request_raw_json": self.request_raw_json,
            "normalized_payload": norm_dict,
            "telemetry": self.telemetry.to_dict(),
            "proxy_error": self.proxy_error,
            "healed": self.healed,
            "heal_actions": list(self.heal_actions),
            "redacted": self.redacted,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CapturedTurn:
        norm_raw = data.get("normalized_payload")
        normalized = NormalizedPayload.from_dict(norm_raw) if isinstance(norm_raw, dict) else None
        telemetry_raw = data.get("telemetry")
        telemetry = (
            CacheTelemetry.from_dict(telemetry_raw)
            if isinstance(telemetry_raw, dict)
            else CacheTelemetry()
        )
        proxy_error = data.get("proxy_error")
        heal_actions_raw = data.get("heal_actions", ())
        heal_actions = (
            tuple(str(a) for a in heal_actions_raw)
            if isinstance(heal_actions_raw, (list, tuple))
            else ()
        )
        return cls(
            turn_id=str(data["turn_id"]),
            session_id=str(data["session_id"]),
            seq_num=int(data["seq_num"]),
            timestamp_utc=str(data["timestamp_utc"]),
            provider=ProviderFormat(str(data.get("provider", ProviderFormat.UNKNOWN.value))),
            endpoint=str(data["endpoint"]),
            model=str(data.get("model", "")),
            ttft_ms=_opt_float(data.get("ttft_ms")),
            total_latency_ms=float(data.get("total_latency_ms", 0.0)),
            status_code=int(data.get("status_code", 0)),
            streamed=bool(data.get("streamed", False)),
            request_raw_json=str(data.get("request_raw_json", "")),
            normalized_payload=normalized,
            telemetry=telemetry,
            proxy_error=None if proxy_error is None else str(proxy_error),
            healed=bool(data.get("healed", False)),
            heal_actions=heal_actions,
            redacted=bool(data.get("redacted", False)),
        )


@dataclass(frozen=True, slots=True)
class BlockAlignment:
    """KV-cache fixed-block prefix alignment between two consecutive turns."""

    block_size: int = 16
    first_divergent_byte: int | None = None
    first_divergent_token: int | None = None
    first_divergent_block: int | None = None
    matched_prefix_tokens: int = 0
    matched_full_blocks: int = 0
    total_prefix_tokens: int = 0
    wasted_recompute_tokens: int = 0
    token_count_mode: TokenCountMode = TokenCountMode.ESTIMATED_CHAR_HEURISTIC
    total_blocks: int = 0
    reusable_blocks: int = 0
    invalidated_blocks: int = 0
    culprit_section: str | None = None
    is_estimated: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_size": self.block_size,
            "first_divergent_byte": self.first_divergent_byte,
            "first_divergent_token": self.first_divergent_token,
            "first_divergent_block": self.first_divergent_block,
            "matched_prefix_tokens": self.matched_prefix_tokens,
            "matched_full_blocks": self.matched_full_blocks,
            "total_prefix_tokens": self.total_prefix_tokens,
            "wasted_recompute_tokens": self.wasted_recompute_tokens,
            "token_count_mode": self.token_count_mode.value,
            "total_blocks": self.total_blocks,
            "reusable_blocks": self.reusable_blocks,
            "invalidated_blocks": self.invalidated_blocks,
            "culprit_section": self.culprit_section,
            "is_estimated": self.is_estimated,
        }


@dataclass(frozen=True, slots=True)
class DivergenceReport:
    """Forensic divergence report produced by the deterministic analyzer."""

    turn_id: str
    previous_turn_id: str | None
    alignment: BlockAlignment
    root_causes: tuple[RootCauseCode, ...]
    summary: str
    recommendation: str
    details: tuple[str, ...] = ()
    seq_num: int = 0
    compared_to_seq_num: int | None = None
    culprit_field: str | None = None
    diff_snippet_before: str | None = None
    diff_snippet_after: str | None = None
    evicted_tokens: int = 0
    json_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "previous_turn_id": self.previous_turn_id,
            "seq_num": self.seq_num,
            "compared_to_seq_num": self.compared_to_seq_num,
            "alignment": self.alignment.to_dict(),
            "root_causes": [code.value for code in self.root_causes],
            "summary": self.summary,
            "recommendation": self.recommendation,
            "details": list(self.details),
            "culprit_field": self.culprit_field,
            "diff_snippet_before": self.diff_snippet_before,
            "diff_snippet_after": self.diff_snippet_after,
            "evicted_tokens": self.evicted_tokens,
            "json_path": self.json_path,
        }


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """Metadata summary of a recorded capture session."""

    session_id: str
    created_at_utc: str
    upstream_url: str | None = None
    metadata_json: str | None = None
    turn_count: int = 0


__all__ = [
    "BlockAlignment",
    "CacheBreakpoint",
    "CacheTelemetry",
    "CapturedTurn",
    "DivergenceReport",
    "NormalizedMessage",
    "NormalizedPayload",
    "ProviderFormat",
    "RootCauseCode",
    "SessionInfo",
    "SystemBlock",
    "TokenCountMode",
    "ToolSnapshot",
    "ToolSpec",
    "canonical_json",
    "sha256_hex",
    "wire_json",
]
