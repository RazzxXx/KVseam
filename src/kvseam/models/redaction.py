"""Volatile-pattern normalization and plaintext-free redaction for ``--redact`` mode."""

from __future__ import annotations

import json
import re

from kvseam.models.parsers import build_raw_prefix_bytes
from kvseam.models.tokenizer import count_tokens
from kvseam.models.types import (
    NormalizedMessage,
    NormalizedPayload,
    ProviderFormat,
    SystemBlock,
    ToolSpec,
    canonical_json,
    sha256_hex,
    wire_json,
)

_VOLATILE_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "iso_timestamp",
        re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"),
        "<TIMESTAMP>",
    ),
    (
        "uuid",
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
        "<UUID>",
    ),
    (
        "request_id",
        re.compile(
            r"(?i)\b(request[_-]?id|trace[_-]?id|session[_-]?id|run[_-]?id)"
            r"(\s*[:=]\s*['\"]?)[A-Za-z0-9._-]+(['\"]?)"
        ),
        r"\1\2<ID>\3",
    ),
    ("date", re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "<DATE>"),
    ("time", re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b"), "<TIME>"),
    ("unix_timestamp", re.compile(r"\b1\d{9}(?:\d{3})?\b"), "<UNIX_TS>"),
    (
        "counter",
        re.compile(r"(?i)\b(turn|step|iteration|attempt)(\s*[:=#]\s*|\s+)\d+\b"),
        r"\1\2<N>",
    ),
)

_SAFE_RUNTIME_OPTION_KEYS = frozenset(
    {
        "options.num_ctx",
        "options.num_gpu",
        "cache_prompt",
        "id_slot",
        "speed",
        "effort",
        "prompt_cache_retention",
    }
)
_SAFE_INT_RUNTIME_OPTION_KEYS = frozenset({"options.num_ctx", "options.num_gpu", "id_slot"})
_SAFE_ENUM_RUNTIME_OPTION_KEYS = frozenset({"speed", "effort", "prompt_cache_retention"})
_SAFE_ENUM_VALUE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_MAX_SYSTEM_PAD = 4096
_MAX_MESSAGE_PAD = 2048


def strip_volatile_patterns(text: str) -> tuple[str, list[str]]:
    """Replace volatile timestamps, UUIDs, IDs, and counters with stable markers."""
    normalized = text
    matched_kinds: list[str] = []
    for label, pattern, replacement in _VOLATILE_PATTERNS:
        updated, count = pattern.subn(replacement, normalized)
        if count > 0:
            matched_kinds.append(label)
            normalized = updated
    return normalized, matched_kinds


def redact_raw_request_json(provider: ProviderFormat, model: str) -> str:
    """Return a minimal plaintext-free JSON placeholder for ``request_raw_json``."""
    return canonical_json(
        {
            "redacted": True,
            "provider": provider.value,
            "model": model,
        }
    )


def _pad_marker(header: str, original_len: int, max_len: int) -> str:
    target_len = min(original_len, max_len)
    pad_len = max(0, target_len - len(header) - 1)
    if pad_len <= 0:
        return f"{header}]"
    return f"{header}:{'.' * pad_len}]"


def _redact_system_block(block: SystemBlock, model: str) -> SystemBlock:
    full_hash = block.sha256 or sha256_hex(block.text)
    stable_text, matched_kinds = strip_volatile_patterns(block.text)
    stable_hash = sha256_hex(stable_text)
    volatile_tag = ",".join(sorted(set(matched_kinds))) if matched_kinds else "none"
    tok_count = count_tokens(block.text, model=model or None).count
    header = (
        f"[REDACTED:sys:{block.index}:h={full_hash[:16]}"
        f":stable={stable_hash[:16]}:volatile={volatile_tag}:tok={tok_count}"
    )
    marker = _pad_marker(header, len(block.text), _MAX_SYSTEM_PAD)
    return SystemBlock(
        index=block.index,
        text=marker,
        cache_control=block.cache_control,
        sha256=full_hash,
    )


def _redact_tool(tool: ToolSpec) -> ToolSpec:
    raw_hash = tool.raw_schema_hash or tool.schema_hash
    redacted_desc = (
        f"[REDACTED:desc:{sha256_hex(tool.description)[:12]}]" if tool.description else ""
    )
    return ToolSpec(
        name=tool.name,
        index=tool.index,
        description=redacted_desc,
        parameters_canonical_json=canonical_json(
            {"redacted": True, "schema_hash": tool.schema_hash}
        ),
        schema_hash=tool.schema_hash,
        parameters_raw_json=wire_json({"redacted": True, "raw_schema_hash": raw_hash}),
        raw_schema_hash=raw_hash,
    )


def _redact_message(
    msg: NormalizedMessage, model: str, tool_names: frozenset[str]
) -> NormalizedMessage:
    content_hash = msg.content_hash or sha256_hex(msg.content)
    tok_count = count_tokens(msg.content, model=model or None).count
    header = f"[REDACTED:msg:{msg.index}:h={content_hash[:16]}:tok={tok_count}"
    marker = _pad_marker(header, len(msg.content), _MAX_MESSAGE_PAD)

    safe_name: str | None = None
    if msg.name is not None:
        if msg.role == "tool" and msg.name in tool_names:
            safe_name = msg.name
        else:
            safe_name = f"redacted:{sha256_hex(msg.name)[:12]}"

    safe_tool_call_id: str | None = None
    if msg.tool_call_id is not None:
        safe_tool_call_id = f"call_{sha256_hex(msg.tool_call_id)[:12]}"

    return NormalizedMessage(
        index=msg.index,
        role=msg.role,
        content=marker,
        content_hash=content_hash,
        name=safe_name,
        tool_call_id=safe_tool_call_id,
    )


def _is_safe_runtime_option(key: str, raw_value: str) -> bool:
    if key not in _SAFE_RUNTIME_OPTION_KEYS:
        return False
    try:
        parsed = json.loads(raw_value)
    except json.JSONDecodeError:
        return key in _SAFE_ENUM_RUNTIME_OPTION_KEYS and bool(
            _SAFE_ENUM_VALUE_RE.fullmatch(raw_value)
        )
    if isinstance(parsed, bool):
        return key == "cache_prompt"
    if isinstance(parsed, int):
        return key in _SAFE_INT_RUNTIME_OPTION_KEYS
    if isinstance(parsed, str):
        return key in _SAFE_ENUM_RUNTIME_OPTION_KEYS and bool(_SAFE_ENUM_VALUE_RE.fullmatch(parsed))
    return False


def _redact_runtime_options(
    runtime_options: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    redacted: list[tuple[str, str]] = []
    for key, value in runtime_options:
        if _is_safe_runtime_option(key, value):
            redacted.append((key, value))
        else:
            redacted.append((key, f"sha256:{sha256_hex(value)[:16]}"))
    return tuple(redacted)


def redact_normalized_payload(payload: NormalizedPayload) -> NormalizedPayload:
    """Strip plaintext from *payload* while preserving hashes, sizes, and forensic metadata."""
    redacted_system = tuple(_redact_system_block(b, payload.model) for b in payload.system_blocks)
    redacted_tools = tuple(_redact_tool(t) for t in payload.tools)
    tool_names = frozenset(t.name for t in payload.tools)
    redacted_messages = tuple(
        _redact_message(m, payload.model, tool_names) for m in payload.messages
    )
    raw_prefix_bytes = build_raw_prefix_bytes(
        redacted_system,
        redacted_tools,
        redacted_messages,
        provider=payload.provider,
    )
    return NormalizedPayload(
        provider=payload.provider,
        model=payload.model,
        system_blocks=redacted_system,
        tools=redacted_tools,
        messages=redacted_messages,
        raw_prefix_bytes=raw_prefix_bytes,
        prefix_hash=sha256_hex(raw_prefix_bytes),
        parse_warnings=payload.parse_warnings,
        runtime_options=_redact_runtime_options(payload.runtime_options),
        has_cache_control=payload.has_cache_control,
        cache_breakpoints=payload.cache_breakpoints,
        uncached_trailing_tool_results=payload.uncached_trailing_tool_results,
    )


__all__ = [
    "redact_normalized_payload",
    "redact_raw_request_json",
    "strip_volatile_patterns",
]
