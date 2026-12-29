"""Deterministic KV-cache root-cause classifier and block-boundary X-Ray."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from kvseam.models import (
    BlockAlignment,
    CapturedTurn,
    DivergenceReport,
    NormalizedPayload,
    ProviderFormat,
    RootCauseCode,
    TokenCountMode,
    count_tokens,
    strip_volatile_patterns,
)

_MODEL_UNLOAD_THRESHOLD_MS = 500.0
_ANCESTOR_LOOKBACK = 10
_REDACTED_DIFF_PLACEHOLDER = "[REDACTED — plaintext stripped, hashes & block metrics preserved]"
_REDACTED_SYS_RE = re.compile(
    r"^\[REDACTED:sys:\d+:h=[0-9a-f]{16}:stable=([0-9a-f]{16}):volatile=([^:\]]+):tok=\d+(?::\.*)?\]$"
)


def _split_prefix_sections(raw_bytes: bytes) -> tuple[bytes, bytes, bytes]:
    sys_parts: list[bytes] = []
    tool_parts: list[bytes] = []
    msg_parts: list[bytes] = []
    for line in raw_bytes.splitlines(keepends=True):
        if line.startswith(b"SYS:"):
            sys_parts.append(line)
        elif line.startswith(b"TOOL:"):
            tool_parts.append(line)
        else:
            msg_parts.append(line)
    return b"".join(sys_parts), b"".join(tool_parts), b"".join(msg_parts)


def _first_diff_offset(a: bytes, b: bytes) -> int | None:
    limit = min(len(a), len(b))
    for idx in range(limit):
        if a[idx] != b[idx]:
            return idx
    if len(b) >= len(a):
        return None
    return limit


def _excerpt_around(raw: bytes, byte_offset: int, radius: int = 64) -> str:
    start = max(0, byte_offset - radius)
    end = min(len(raw), byte_offset + radius)
    snippet = raw[start:end].decode("utf-8", errors="replace").replace("\n", "\\n")
    return snippet


def compute_block_alignment(
    prev: NormalizedPayload,
    curr: NormalizedPayload,
    *,
    model: str = "",
    block_size: int = 16,
) -> BlockAlignment:
    """Compute fixed-block KV-cache alignment between *prev* and *curr* payloads."""
    if block_size <= 0:
        raise ValueError("block_size must be positive")

    prev_bytes = prev.raw_prefix_bytes
    curr_bytes = curr.raw_prefix_bytes
    effective_model = model or curr.model or prev.model
    first_byte = _first_diff_offset(prev_bytes, curr_bytes)

    prev_text = prev_bytes.decode("utf-8", errors="replace")
    curr_text = curr_bytes.decode("utf-8", errors="replace")
    prev_count = count_tokens(prev_text, model=effective_model or None)
    curr_count = count_tokens(curr_text, model=effective_model or None)
    is_estimated = curr_count.mode is TokenCountMode.ESTIMATED_CHAR_HEURISTIC

    total_prefix_tokens = curr_count.count
    prev_total_tokens = prev_count.count
    total_blocks = math.ceil(total_prefix_tokens / block_size) if total_prefix_tokens > 0 else 0

    if first_byte is None:
        matched_tokens = prev_total_tokens
        reusable_blocks = matched_tokens // block_size
        return BlockAlignment(
            block_size=block_size,
            first_divergent_byte=None,
            first_divergent_token=None,
            first_divergent_block=None,
            matched_prefix_tokens=matched_tokens,
            matched_full_blocks=reusable_blocks,
            total_prefix_tokens=total_prefix_tokens,
            wasted_recompute_tokens=0,
            token_count_mode=curr_count.mode,
            total_blocks=total_blocks,
            reusable_blocks=reusable_blocks,
            invalidated_blocks=0,
            culprit_section=None,
            is_estimated=is_estimated,
        )

    prev_sys, prev_tool, _ = _split_prefix_sections(prev_bytes)
    curr_sys, curr_tool, _ = _split_prefix_sections(curr_bytes)
    if curr.provider is ProviderFormat.ANTHROPIC_MESSAGES:
        if prev_tool != curr_tool:
            culprit_section = "tools"
        elif prev_sys != curr_sys:
            culprit_section = "system"
        else:
            culprit_section = "messages"
    else:
        if prev_sys != curr_sys:
            culprit_section = "system"
        elif prev_tool != curr_tool:
            culprit_section = "tools"
        else:
            culprit_section = "messages"

    matched_text = prev_bytes[:first_byte].decode("utf-8", errors="replace")
    matched_raw = count_tokens(matched_text, model=effective_model or None).count
    matched_tokens = min(matched_raw, min(prev_total_tokens, total_prefix_tokens))
    reusable_blocks = matched_tokens // block_size
    first_token = matched_tokens
    first_block = first_token // block_size
    invalidated_blocks = max(0, total_blocks - reusable_blocks)
    wasted_tokens = max(
        0, min(prev_total_tokens, total_prefix_tokens) - reusable_blocks * block_size
    )

    return BlockAlignment(
        block_size=block_size,
        first_divergent_byte=first_byte,
        first_divergent_token=first_token,
        first_divergent_block=first_block,
        matched_prefix_tokens=matched_tokens,
        matched_full_blocks=reusable_blocks,
        total_prefix_tokens=total_prefix_tokens,
        wasted_recompute_tokens=wasted_tokens,
        token_count_mode=curr_count.mode,
        total_blocks=total_blocks,
        reusable_blocks=reusable_blocks,
        invalidated_blocks=invalidated_blocks,
        culprit_section=culprit_section,
        is_estimated=is_estimated,
    )


def _system_matches(
    a: NormalizedPayload,
    b: NormalizedPayload,
    *,
    allow_volatile: bool = True,
) -> bool:
    if a.system_blocks == b.system_blocks:
        return True
    if not allow_volatile or len(a.system_blocks) != len(b.system_blocks):
        return False
    for blk_a, blk_b in zip(a.system_blocks, b.system_blocks, strict=True):
        if blk_a.cache_control != blk_b.cache_control:
            return False
        m_a = _REDACTED_SYS_RE.match(blk_a.text)
        m_b = _REDACTED_SYS_RE.match(blk_b.text)
        if m_a is not None and m_b is not None:
            if m_a.group(1) != m_b.group(1):
                return False
            continue
        norm_a, _ = strip_volatile_patterns(blk_a.text)
        norm_b, _ = strip_volatile_patterns(blk_b.text)
        if norm_a != norm_b:
            return False
    return True


def _default_min_cacheable(turn: CapturedTurn, block_size: int) -> int:
    if turn.provider is ProviderFormat.OLLAMA_CHAT:
        return block_size
    raw_usage = turn.telemetry.raw_usage_json or ""
    if turn.provider is ProviderFormat.OPENAI_CHAT and '"timings"' in raw_usage:
        return block_size
    return 1024


def _has_anthropic_cache_control(turn: CapturedTurn) -> bool:
    norm = turn.normalized_payload
    if norm is not None and (
        norm.has_cache_control or any(block.cache_control for block in norm.system_blocks)
    ):
        return True
    return "cache_control" in turn.request_raw_json


def _parse_utc_epoch(timestamp_utc: str) -> float | None:
    if not timestamp_utc:
        return None
    normalized = timestamp_utc.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _expected_ttl_seconds(turn: CapturedTurn, explicit_ttl: int | None) -> float | None:
    if explicit_ttl is not None:
        return float(explicit_ttl)
    # Local runtimes have no fixed 5m cloud cache TTL; require explicit --ttl-seconds.
    if turn.provider in (ProviderFormat.OLLAMA_CHAT, ProviderFormat.UNKNOWN):
        return None
    raw_usage = turn.telemetry.raw_usage_json or ""
    if turn.provider is ProviderFormat.OPENAI_CHAT and '"timings"' in raw_usage:
        return None
    ep_low = turn.endpoint.lower()
    if ep_low.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]")):
        return None
    norm = turn.normalized_payload
    if norm is not None:
        opts = dict(norm.runtime_options)
        if turn.provider is ProviderFormat.ANTHROPIC_MESSAGES:
            if any(bp.ttl == "1h" for bp in norm.cache_breakpoints):
                return 3600.0
            return 300.0
        if turn.provider in (ProviderFormat.OPENAI_CHAT, ProviderFormat.OPENAI_RESPONSES):
            if opts.get("prompt_cache_retention") == '"24h"':
                return 86400.0
            return 300.0
        if turn.provider is ProviderFormat.GEMINI_GENERATE:
            if "cached_content" in opts:
                return 3600.0
            return 300.0
    return None


def _audit_anthropic_breakpoints(
    curr: NormalizedPayload,
    causes: list[RootCauseCode],
) -> tuple[list[str], str | None]:
    if curr.provider is not ProviderFormat.ANTHROPIC_MESSAGES:
        return [], None
    findings: list[str] = []
    culprit: str | None = None
    bps = curr.cache_breakpoints

    if len(bps) > 4:
        findings.append(
            f"Anthropic hard limit exceeded: {len(bps)} cache_control breakpoints (max 4)."
        )
        culprit = "cache_control"

    has_top_level = any(bp.location == "top_level" for bp in bps)
    if not has_top_level and curr.uncached_trailing_tool_results >= 2:
        findings.append(
            f"{curr.uncached_trailing_tool_results} trailing tool_result blocks sit after "
            "the last cache_control breakpoint."
        )
        if culprit is None:
            culprit = "messages[].tool_result"

    has_downstream_bp = any(
        bp.location.startswith("system[") or bp.location.startswith("messages[") for bp in bps
    )
    has_msg_bp = any(bp.location.startswith("messages[") for bp in bps)
    if has_downstream_bp and any(
        c in causes for c in (RootCauseCode.TOOL_ORDER_DRIFT, RootCauseCode.TOOL_SCHEMA_MUTATION)
    ):
        findings.append("Tool drift occurred before an active downstream cache_control breakpoint.")
        if culprit is None:
            culprit = "tools[]"
    elif has_msg_bp and RootCauseCode.VOLATILE_SYSTEM_FIELD in causes:
        findings.append(
            "Volatile field mutated in system prompt before an active message cache breakpoint."
        )
        if culprit is None:
            culprit = "system_blocks"

    return findings, culprit


def _runner_options_recommendation(changed_keys: list[str]) -> str:
    if "cache_prompt" in changed_keys:
        return (
            "Enable cache_prompt: true on llama.cpp / llama-server requests to keep KV-cache "
            "prefix reuse active across turns."
        )
    if "id_slot" in changed_keys:
        return (
            "Pin a stable id_slot per conversation on llama.cpp / llama-server so consecutive "
            "turns hit the same KV-cache slot."
        )
    if "options.num_ctx" in changed_keys or "options.num_gpu" in changed_keys:
        return (
            "Pin a consistent options.num_ctx and options.num_gpu across requests to prevent "
            "Ollama runner reloads and KV-cache invalidation."
        )
    if "keep_alive" in changed_keys:
        return "Keep keep_alive consistent (e.g. '30m' or -1) so the runner stays resident."
    if any(k in changed_keys for k in ("thinking", "effort", "output_config.effort")):
        return (
            "Avoid toggling thinking/effort mid-session; Anthropic thinking/effort settings "
            "invalidate cached message prefixes."
        )
    if any(
        k in changed_keys
        for k in ("prompt_cache_key", "prompt_cache_retention", "prompt_cache_options")
    ):
        return (
            "Keep prompt_cache_key, prompt_cache_retention, and prompt_cache_options stable "
            "across turns so OpenAI routes requests to the same cache bucket."
        )
    if "cached_content" in changed_keys or "tool_config" in changed_keys:
        return "Keep Gemini cachedContent reference and toolConfig stable across turns."
    if "speed" in changed_keys:
        return (
            "Avoid switching Anthropic speed mode ('fast' vs 'standard') mid-session; "
            "different speed tiers do not share prompt caches."
        )
    if "cache_salt" in changed_keys:
        return (
            "Keep vLLM cache_salt constant within a tenant/session so requests stay "
            "in the same prefix cache namespace."
        )
    if "previous_response_id" in changed_keys:
        return (
            "Keep Responses API previous_response_id chaining consistent rather than "
            "resetting or alternating chains mid-session."
        )
    if "tool_choice" in changed_keys:
        return (
            "Keep tool_choice stable across turns; changing tool_choice can invalidate "
            "tool/system prompt caches."
        )
    return "Keep runner/output options (e.g. response_format) consistent across turns in a session."


def _first_json_diff_path(a: Any, b: Any, base_path: str) -> str:
    if type(a) is not type(b):
        return base_path
    if isinstance(a, dict) and isinstance(b, dict):
        keys_a = list(a.keys())
        keys_b = list(b.keys())
        for idx, key in enumerate(keys_a):
            if idx >= len(keys_b):
                return f"{base_path}.{key}"
            if key != keys_b[idx]:
                return f"{base_path}.{key}"
            if a[key] != b[key] or (
                isinstance(a[key], dict)
                and isinstance(b[key], dict)
                and list(a[key].keys()) != list(b[key].keys())
            ):
                return _first_json_diff_path(a[key], b[key], f"{base_path}.{key}")
        if len(keys_b) > len(keys_a):
            return f"{base_path}.{keys_b[len(keys_a)]}"
        return base_path
    if isinstance(a, list) and isinstance(b, list):
        for idx in range(min(len(a), len(b))):
            if a[idx] != b[idx]:
                return _first_json_diff_path(a[idx], b[idx], f"{base_path}[{idx}]")
        if len(a) != len(b):
            return f"{base_path}[{min(len(a), len(b))}]"
    return base_path


def _compute_divergence_json_path(
    prev: NormalizedPayload,
    curr: NormalizedPayload,
    alignment: BlockAlignment,
) -> str | None:
    section = alignment.culprit_section
    if section == "system":
        limit = min(len(prev.system_blocks), len(curr.system_blocks))
        for idx in range(limit):
            if prev.system_blocks[idx] != curr.system_blocks[idx]:
                return f"$.system[{idx}]"
        if len(prev.system_blocks) != len(curr.system_blocks):
            return f"$.system[{limit}]"
        return "$.system"

    if section == "tools":
        schema_key = (
            "input_schema"
            if curr.provider is ProviderFormat.ANTHROPIC_MESSAGES
            else (
                "parameters"
                if curr.provider is ProviderFormat.GEMINI_GENERATE
                else "function.parameters"
            )
        )
        limit = min(len(prev.tools), len(curr.tools))
        for idx in range(limit):
            ta = prev.tools[idx]
            tb = curr.tools[idx]
            if ta.name != tb.name:
                return f"$.tools[{idx}].name"
            if ta.description != tb.description:
                return f"$.tools[{idx}].description"
            raw_a = ta.parameters_raw_json or ta.parameters_canonical_json
            raw_b = tb.parameters_raw_json or tb.parameters_canonical_json
            if raw_a != raw_b:
                base = f"$.tools[{idx}].{schema_key}"
                try:
                    parsed_a = json.loads(raw_a)
                    parsed_b = json.loads(raw_b)
                except json.JSONDecodeError:
                    return base
                return _first_json_diff_path(parsed_a, parsed_b, base)
        if len(prev.tools) != len(curr.tools):
            return f"$.tools[{limit}]"
        return "$.tools"

    if section == "messages":
        limit = min(len(prev.messages), len(curr.messages))
        for idx in range(limit):
            ma = prev.messages[idx]
            mb = curr.messages[idx]
            if ma.role != mb.role:
                return f"$.messages[{idx}].role"
            if ma.content != mb.content:
                return f"$.messages[{idx}].content"
            if ma != mb:
                return f"$.messages[{idx}]"
        if len(prev.messages) != len(curr.messages):
            return f"$.messages[{limit}]"
        return "$.messages"
    return None


def _classify_system_change(
    prev: NormalizedPayload,
    curr: NormalizedPayload,
) -> tuple[RootCauseCode, str, list[str], str, str]:
    details: list[str] = []
    if len(prev.system_blocks) == len(curr.system_blocks):
        all_volatile = True
        found_kinds: list[str] = []
        first_idx = 0
        for idx, (blk_a, blk_b) in enumerate(
            zip(prev.system_blocks, curr.system_blocks, strict=True)
        ):
            if blk_a == blk_b:
                continue
            if first_idx == 0 and details == []:
                first_idx = idx
            m_a = _REDACTED_SYS_RE.match(blk_a.text)
            m_b = _REDACTED_SYS_RE.match(blk_b.text)
            if m_a is not None and m_b is not None:
                norm_a = m_a.group(1)
                norm_b = m_b.group(1)
                kinds_a = [k for k in m_a.group(2).split(",") if k and k != "none"]
                kinds_b = [k for k in m_b.group(2).split(",") if k and k != "none"]
            else:
                norm_a, kinds_a = strip_volatile_patterns(blk_a.text)
                norm_b, kinds_b = strip_volatile_patterns(blk_b.text)
            if (
                blk_a.cache_control == blk_b.cache_control
                and norm_a == norm_b
                and (kinds_a or kinds_b)
            ):
                kinds_str = ", ".join(sorted(set(kinds_a + kinds_b)))
                found_kinds.extend(sorted(set(kinds_a + kinds_b)))
                details.append(f"system_blocks[{idx}] volatile pattern(s): {kinds_str}")
            else:
                all_volatile = False
                details.append(f"system_blocks[{idx}] content changed")
        if all_volatile and found_kinds:
            unique_kinds = ", ".join(sorted(set(found_kinds)))
            return (
                RootCauseCode.VOLATILE_SYSTEM_FIELD,
                f"system_blocks[{first_idx}]",
                details,
                f"Volatile field ({unique_kinds}) mutated in system_blocks[{first_idx}].",
                "Move dynamic timestamps, UUIDs, request IDs, and counters out of the static "
                "system prefix into the latest user message or tool metadata.",
            )
    return (
        RootCauseCode.SYSTEM_PROMPT_SWAP,
        "system_blocks",
        details or ["system_blocks count or instructions changed"],
        "System prompt instructions changed substantially between turns.",
        "Keep system instructions stable across a session or isolate auxiliary tasks "
        "(e.g., title generation) onto a separate session/prefix.",
    )


def _classify_tool_change(
    prev: NormalizedPayload,
    curr: NormalizedPayload,
) -> tuple[list[RootCauseCode], str, list[str]]:
    causes: list[RootCauseCode] = []
    details: list[str] = []
    culprit_field = "tools"

    prev_names = [t.name for t in prev.tools]
    curr_names = [t.name for t in curr.tools]
    prev_by_name = {t.name: t for t in prev.tools}
    curr_by_name = {t.name: t for t in curr.tools}

    added = [name for name in curr_names if name not in prev_by_name]
    removed = [name for name in prev_names if name not in curr_by_name]
    if added or removed:
        causes.append(RootCauseCode.TOOL_SCHEMA_MUTATION)
        if added:
            details.append(f"tools added: {', '.join(added)}")
        if removed:
            details.append(f"tools removed: {', '.join(removed)}")
        culprit_field = f"tools.{(added or removed)[0]}"

    semantic_mutated: list[str] = []
    key_order_mutated: list[str] = []
    for name, tool_b in curr_by_name.items():
        tool_a = prev_by_name.get(name)
        if tool_a is None:
            continue
        if tool_a.schema_hash != tool_b.schema_hash:
            semantic_mutated.append(name)
            details.append(f"tool '{name}' schema or description mutated")
        elif (tool_a.raw_schema_hash or tool_a.schema_hash) != (
            tool_b.raw_schema_hash or tool_b.schema_hash
        ):
            key_order_mutated.append(name)
            details.append(f"tool '{name}' JSON key-order mutation (semantically identical)")

    if semantic_mutated or key_order_mutated:
        if RootCauseCode.TOOL_SCHEMA_MUTATION not in causes:
            causes.append(RootCauseCode.TOOL_SCHEMA_MUTATION)
        culprit_field = f"tools.{(semantic_mutated or key_order_mutated)[0]}"

    shared_prev = [n for n in prev_names if n in curr_by_name]
    shared_curr = [n for n in curr_names if n in prev_by_name]
    if shared_prev != shared_curr:
        causes.append(RootCauseCode.TOOL_ORDER_DRIFT)
        details.append(f"tool declaration order changed: {shared_prev} -> {shared_curr}")
        if not added and not removed and not semantic_mutated and not key_order_mutated:
            culprit_field = "tools[]"

    return causes, culprit_field, details


def diff_turns(
    turn_a: CapturedTurn,
    turn_b: CapturedTurn,
    *,
    block_size: int = 16,
    min_cacheable_tokens: int | None = None,
    ttl_seconds: int | None = None,
) -> DivergenceReport:
    """Compare two captured turns and emit a deterministic :class:`DivergenceReport`."""
    prev = turn_a.normalized_payload
    curr = turn_b.normalized_payload
    if prev is None or curr is None:
        return DivergenceReport(
            turn_id=turn_b.turn_id,
            previous_turn_id=turn_a.turn_id,
            alignment=BlockAlignment(block_size=block_size),
            root_causes=(RootCauseCode.NONE,),
            summary="Cannot align turns because normalized payload is missing.",
            recommendation="Verify request payload parsing (turn may have hit fail-open fallback).",
            details=("missing_normalized_payload",),
            seq_num=turn_b.seq_num,
            compared_to_seq_num=turn_a.seq_num,
        )

    alignment = compute_block_alignment(
        prev,
        curr,
        model=turn_b.model or prev.model,
        block_size=block_size,
    )

    # Case 1: Byte-exact prefix match (clean append or identical request)
    if alignment.first_divergent_byte is None:
        tel = turn_b.telemetry
        cached = tel.cached_tokens
        prompt_toks = tel.prompt_tokens
        effective_min = (
            min_cacheable_tokens
            if min_cacheable_tokens is not None
            else _default_min_cacheable(turn_b, block_size)
        )
        anthropic_opt_in_ok = (
            turn_b.provider is not ProviderFormat.ANTHROPIC_MESSAGES
            or _has_anthropic_cache_control(turn_b)
        )
        prev_opts = dict(prev.runtime_options)
        curr_opts = dict(curr.runtime_options)
        changed_opt_keys = sorted(
            k for k in set(prev_opts) | set(curr_opts) if prev_opts.get(k) != curr_opts.get(k)
        )
        base_tokens = (
            min(turn_a.telemetry.prompt_tokens, prompt_toks)
            if (turn_a.telemetry.prompt_tokens is not None and prompt_toks is not None)
            else min(
                alignment.matched_prefix_tokens, prompt_toks or alignment.matched_prefix_tokens
            )
        )
        expected_reusable = (base_tokens // block_size) * block_size
        cache_drop = (
            cached is not None
            and expected_reusable >= effective_min
            and cached < expected_reusable * 0.5
        )
        creation_spike = (
            tel.cache_creation_tokens is not None
            and expected_reusable >= effective_min
            and tel.cache_creation_tokens >= expected_reusable * 0.5
            and (cached is None or cached < expected_reusable * 0.5)
        )
        evicted_tok = (
            max(0, expected_reusable - (cached or 0)) if (cache_drop or creation_spike) else 0
        )
        high_load = (
            tel.load_duration_ms is not None and tel.load_duration_ms >= _MODEL_UNLOAD_THRESHOLD_MS
        )
        cache_prompt_disabled = curr_opts.get("cache_prompt") == "false"

        # 1. MODEL_SWITCH (mutually exclusive with SERVER_EVICTION_SUSPECTED)
        if (
            turn_a.model
            and turn_b.model
            and turn_a.model != turn_b.model
            and (
                cache_drop
                or creation_spike
                or (cached is not None and cached == 0 and expected_reusable >= block_size)
            )
        ):
            switch_evicted = (
                max(0, expected_reusable - (cached or 0)) if expected_reusable >= block_size else 0
            )
            return DivergenceReport(
                turn_id=turn_b.turn_id,
                previous_turn_id=turn_a.turn_id,
                alignment=alignment,
                root_causes=(RootCauseCode.MODEL_SWITCH,),
                summary=(
                    f"Prefix matched byte-for-byte, but model switched "
                    f"({turn_a.model} -> {turn_b.model}) and cache dropped."
                ),
                recommendation=(
                    "Keep a single model per conversation/cache lane; KV and prompt caches "
                    "are isolated per model."
                ),
                details=(
                    f"model: {turn_a.model} -> {turn_b.model}",
                    f"backend_cached={cached}, expected>={expected_reusable}",
                ),
                seq_num=turn_b.seq_num,
                compared_to_seq_num=turn_a.seq_num,
                culprit_field="model",
                evicted_tokens=switch_evicted,
                json_path="$.model",
            )

        # 2. RUNNER_OPTIONS_DRIFT
        if (changed_opt_keys and (cache_drop or high_load or cached is None)) or (
            cache_prompt_disabled and (cache_drop or cached is None)
        ):
            opt_keys = list(changed_opt_keys)
            if cache_prompt_disabled and "cache_prompt" not in opt_keys:
                opt_keys.insert(0, "cache_prompt")
            keys_label = ", ".join(opt_keys)
            return DivergenceReport(
                turn_id=turn_b.turn_id,
                previous_turn_id=turn_a.turn_id,
                alignment=alignment,
                root_causes=(RootCauseCode.RUNNER_OPTIONS_DRIFT,),
                summary=(
                    f"Prefix text matched byte-for-byte, but runtime option(s) changed "
                    f"or disabled caching: {keys_label}."
                ),
                recommendation=_runner_options_recommendation(opt_keys),
                details=tuple(
                    f"{k}: {prev_opts.get(k, '<unset>')} -> {curr_opts.get(k, '<unset>')}"
                    for k in opt_keys
                ),
                seq_num=turn_b.seq_num,
                compared_to_seq_num=turn_a.seq_num,
                culprit_field=opt_keys[0],
                evicted_tokens=evicted_tok,
                json_path=f"$.{opt_keys[0]}",
            )

        # 3. PARALLEL_COLD_RACE (concurrent dispatch before parent's TTFT)
        ts_a = _parse_utc_epoch(turn_a.timestamp_utc)
        ts_b = _parse_utc_epoch(turn_b.timestamp_utc)
        idle_seconds = (ts_b - ts_a) if (ts_a is not None and ts_b is not None) else None
        if (
            turn_a.ttft_ms is not None
            and turn_a.ttft_ms > 0
            and idle_seconds is not None
            and 0.0 <= idle_seconds < (turn_a.ttft_ms / 1000.0)
            and expected_reusable >= block_size
            and (
                cache_drop
                or creation_spike
                or (cached is not None and cached < expected_reusable * 0.5)
            )
        ):
            race_evicted = max(0, expected_reusable - (cached or 0))
            return DivergenceReport(
                turn_id=turn_b.turn_id,
                previous_turn_id=turn_a.turn_id,
                alignment=alignment,
                root_causes=(RootCauseCode.PARALLEL_COLD_RACE,),
                summary=(
                    f"Concurrent request dispatched {idle_seconds * 1000:.0f}ms after "
                    f"turn #{turn_a.seq_num} (before its {turn_a.ttft_ms:.0f}ms TTFT), "
                    "causing a cold-cache stampede."
                ),
                recommendation=(
                    "Wait for the first response to start streaming before fanning out "
                    "parallel sub-agent requests sharing the same prefix."
                ),
                details=(
                    f"dispatch_delta_ms={idle_seconds * 1000:.1f}",
                    f"parent_ttft_ms={turn_a.ttft_ms:.1f}",
                    f"backend_cached={cached}, expected>={expected_reusable}",
                ),
                seq_num=turn_b.seq_num,
                compared_to_seq_num=turn_a.seq_num,
                culprit_field="concurrency.ttft_overlap",
                evicted_tokens=race_evicted,
                json_path=None,
            )

        if (
            prompt_toks is not None
            and prompt_toks >= effective_min
            and anthropic_opt_in_ok
            and (cache_drop or creation_spike)
        ):
            # 4. MODEL_UNLOADED_EVICTION
            if high_load:
                assert tel.load_duration_ms is not None
                return DivergenceReport(
                    turn_id=turn_b.turn_id,
                    previous_turn_id=turn_a.turn_id,
                    alignment=alignment,
                    root_causes=(RootCauseCode.MODEL_UNLOADED_EVICTION,),
                    summary=(
                        f"Prefix matched byte-for-byte, but cached_tokens dropped to "
                        f"{cached or 0}/{expected_reusable} after {tel.load_duration_ms:.0f}ms "
                        "load."
                    ),
                    recommendation=(
                        "Increase Ollama keep_alive (e.g. keep_alive: '30m' or -1) to prevent "
                        "the model and its KV-cache from being unloaded between turns."
                    ),
                    details=(
                        f"load_duration_ms={tel.load_duration_ms:.1f}",
                        f"backend_cached={cached}, expected>={expected_reusable}",
                    ),
                    seq_num=turn_b.seq_num,
                    compared_to_seq_num=turn_a.seq_num,
                    culprit_field="runtime.keep_alive",
                    evicted_tokens=evicted_tok,
                    json_path="$.keep_alive",
                )

            # 5. CACHE_TTL_EXPIRED (cloud TTL or explicit --ttl-seconds only)
            expected_ttl = _expected_ttl_seconds(turn_b, ttl_seconds)
            if (
                expected_ttl is not None
                and idle_seconds is not None
                and idle_seconds > expected_ttl
            ):
                return DivergenceReport(
                    turn_id=turn_b.turn_id,
                    previous_turn_id=turn_a.turn_id,
                    alignment=alignment,
                    root_causes=(RootCauseCode.CACHE_TTL_EXPIRED,),
                    summary=(
                        f"Prefix matched byte-for-byte, but cache expired after "
                        f"{idle_seconds:.0f}s idle (TTL={expected_ttl:.0f}s)."
                    ),
                    recommendation=(
                        "Consider upgrading to a longer cache TTL (e.g. Anthropic 1h cache_control "
                        "or OpenAI 24h retention) if idle pauses routinely exceed the current TTL."
                    ),
                    details=(
                        f"idle_seconds={idle_seconds:.1f}",
                        f"expected_ttl_seconds={expected_ttl:.0f}",
                        f"backend_cached={cached}, expected>={expected_reusable}",
                    ),
                    seq_num=turn_b.seq_num,
                    compared_to_seq_num=turn_a.seq_num,
                    culprit_field="cache.ttl",
                    evicted_tokens=evicted_tok,
                )

            # 6. SERVER_EVICTION_SUSPECTED
            if cached is not None:
                return DivergenceReport(
                    turn_id=turn_b.turn_id,
                    previous_turn_id=turn_a.turn_id,
                    alignment=alignment,
                    root_causes=(RootCauseCode.SERVER_EVICTION_SUSPECTED,),
                    summary=(
                        f"Prefix matched byte-for-byte, yet backend cached only "
                        f"{cached} of ~{expected_reusable} reusable tokens."
                    ),
                    recommendation=(
                        "Check server KV-cache capacity (LRU eviction), TTL expiration, "
                        "or routing affinity across backend replicas."
                    ),
                    details=(
                        f"backend_cached={cached}, expected>={expected_reusable}",
                        f"min_cacheable_tokens={effective_min}",
                    ),
                    seq_num=turn_b.seq_num,
                    compared_to_seq_num=turn_a.seq_num,
                    culprit_field="server.kv_cache",
                    evicted_tokens=evicted_tok,
                )

        bp_findings, bp_culprit = _audit_anthropic_breakpoints(curr, [])
        if bp_findings:
            return DivergenceReport(
                turn_id=turn_b.turn_id,
                previous_turn_id=turn_a.turn_id,
                alignment=alignment,
                root_causes=(RootCauseCode.BREAKPOINT_MISCONFIGURED,),
                summary=bp_findings[0],
                recommendation=(
                    "Keep <= 4 cache_control breakpoints per request and enable top-level "
                    "automatic caching or place a trailing breakpoint after recent tool_result "
                    "blocks."
                ),
                details=tuple(bp_findings),
                seq_num=turn_b.seq_num,
                compared_to_seq_num=turn_a.seq_num,
                culprit_field=bp_culprit,
            )

        return DivergenceReport(
            turn_id=turn_b.turn_id,
            previous_turn_id=turn_a.turn_id,
            alignment=alignment,
            root_causes=(RootCauseCode.NONE,),
            summary="Clean prefix extension; no KV-cache invalidation detected.",
            recommendation="No action required.",
            details=(),
            seq_num=turn_b.seq_num,
            compared_to_seq_num=turn_a.seq_num,
        )

    # Case 2: Prefix diverged
    causes: list[RootCauseCode] = []
    details: list[str] = []
    summary = ""
    recommendation = ""
    culprit_field: str | None = None

    if prev.system_blocks != curr.system_blocks:
        sys_code, sys_field, sys_details, sys_summary, sys_rec = _classify_system_change(prev, curr)
        causes.append(sys_code)
        details.extend(sys_details)
        culprit_field = sys_field
        summary = sys_summary
        recommendation = sys_rec

    if prev.tools != curr.tools:
        tool_causes, tool_field, tool_details = _classify_tool_change(prev, curr)
        for code in tool_causes:
            if code not in causes:
                causes.append(code)
        details.extend(tool_details)
        if culprit_field is None:
            culprit_field = tool_field
        if not summary:
            if tool_causes == [RootCauseCode.TOOL_ORDER_DRIFT]:
                summary = "Tool definitions are identical, but declaration order changed."
                recommendation = "Sort tools[] deterministically by name before sending requests."
            elif any("key-order mutation" in d for d in tool_details) and not any(
                "schema or description mutated" in d or "added:" in d or "removed:" in d
                for d in tool_details
            ):
                summary = "Tool JSON Schema keys were reordered (semantically identical)."
                recommendation = (
                    "Canonicalize tool schemas with sorted keys (sort_keys=True) before "
                    "serialization to preserve KV-cache prefix bytes."
                )
            else:
                summary = "Tool definitions or schemas changed mid-session."
                recommendation = (
                    "Keep tool sets and JSON schemas frozen per session; version or canonicalize "
                    "MCP tool definitions before building prompts."
                )

    if prev.messages != curr.messages:
        msg_diverged = _first_diff_offset(
            _split_prefix_sections(prev.raw_prefix_bytes)[2],
            _split_prefix_sections(curr.raw_prefix_bytes)[2],
        )
        if msg_diverged is not None:
            if (
                not causes
                and prev.messages
                and curr.messages
                and prev.messages[0].content != curr.messages[0].content
            ):
                norm_a, kinds_a = strip_volatile_patterns(prev.messages[0].content)
                norm_b, kinds_b = strip_volatile_patterns(curr.messages[0].content)
                if norm_a == norm_b and (kinds_a or kinds_b):
                    unique_kinds = ", ".join(sorted(set(kinds_a + kinds_b)))
                    causes.append(RootCauseCode.VOLATILE_SYSTEM_FIELD)
                    details.append(f"messages[0] volatile pattern(s): {unique_kinds}")
                    culprit_field = "messages[0]"
                    summary = f"Volatile field ({unique_kinds}) mutated in initial message."
                    recommendation = (
                        "Move dynamic timestamps, UUIDs, and counters out of the leading message "
                        "to keep earlier KV blocks reusable."
                    )
            if not causes:
                causes.append(RootCauseCode.HISTORY_PREFIX_SHIFT)
                details.append(
                    f"messages prefix diverged ({len(prev.messages)} -> {len(curr.messages)} msgs)"
                )
                culprit_field = "messages[0]"
                summary = "Conversation history prefix was truncated, compacted, or edited."
                recommendation = (
                    "Append-only history preserves KV-cache; batch compaction at session "
                    "boundaries instead of sliding-window trimming every turn."
                )

    if not causes:
        causes.append(RootCauseCode.HISTORY_PREFIX_SHIFT)
        summary = "Request prefix bytes diverged from previous turn."
        recommendation = "Inspect diff snippets to stabilize the mutable prefix field."

    bp_findings, _ = _audit_anthropic_breakpoints(curr, causes)
    if bp_findings:
        causes.append(RootCauseCode.BREAKPOINT_MISCONFIGURED)
        details.extend(bp_findings)

    if turn_a.redacted or turn_b.redacted:
        diff_before = _REDACTED_DIFF_PLACEHOLDER
        diff_after = _REDACTED_DIFF_PLACEHOLDER
    else:
        diff_before = _excerpt_around(prev.raw_prefix_bytes, alignment.first_divergent_byte)
        diff_after = _excerpt_around(curr.raw_prefix_bytes, alignment.first_divergent_byte)

    json_path = _compute_divergence_json_path(prev, curr, alignment)
    return DivergenceReport(
        turn_id=turn_b.turn_id,
        previous_turn_id=turn_a.turn_id,
        alignment=alignment,
        root_causes=tuple(causes),
        summary=summary,
        recommendation=recommendation,
        details=tuple(details),
        seq_num=turn_b.seq_num,
        compared_to_seq_num=turn_a.seq_num,
        culprit_field=culprit_field,
        diff_snippet_before=diff_before,
        diff_snippet_after=diff_after,
        json_path=json_path,
    )


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = (len(ordered) - 1) * pct
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


@dataclass(frozen=True, slots=True)
class SessionAnalysis:
    """Aggregated forensic analysis for a single captured session."""

    session_id: str
    block_size: int
    turn_count: int
    analyzed_pairs: int
    prefix_reuse_rate: float | None
    reused_prefix_tokens: int
    comparable_prior_tokens: int
    wasted_recompute_tokens: int
    invalidated_blocks: int
    backend_cached_tokens: int | None
    backend_prompt_tokens: int | None
    backend_cache_hit_rate: float | None
    ttft_p50_ms: float | None
    ttft_p95_ms: float | None
    avg_ttft_hit_ms: float | None
    avg_ttft_miss_ms: float | None
    is_estimated: bool
    root_cause_counts: tuple[tuple[RootCauseCode, int], ...]
    turn_reports: tuple[DivergenceReport, ...]
    healed_turns: int = 0
    total_evicted_tokens: int = 0
    redacted_turns: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "block_size": self.block_size,
            "turn_count": self.turn_count,
            "analyzed_pairs": self.analyzed_pairs,
            "prefix_reuse_rate": self.prefix_reuse_rate,
            "reused_prefix_tokens": self.reused_prefix_tokens,
            "comparable_prior_tokens": self.comparable_prior_tokens,
            "wasted_recompute_tokens": self.wasted_recompute_tokens,
            "invalidated_blocks": self.invalidated_blocks,
            "backend_cached_tokens": self.backend_cached_tokens,
            "backend_prompt_tokens": self.backend_prompt_tokens,
            "backend_cache_hit_rate": self.backend_cache_hit_rate,
            "ttft_p50_ms": self.ttft_p50_ms,
            "ttft_p95_ms": self.ttft_p95_ms,
            "avg_ttft_hit_ms": self.avg_ttft_hit_ms,
            "avg_ttft_miss_ms": self.avg_ttft_miss_ms,
            "is_estimated": self.is_estimated,
            "root_cause_counts": [
                {"code": code.value, "count": count} for code, count in self.root_cause_counts
            ],
            "turn_reports": [report.to_dict() for report in self.turn_reports],
            "healed_turns": self.healed_turns,
            "total_evicted_tokens": self.total_evicted_tokens,
            "redacted_turns": self.redacted_turns,
        }


def analyze_session(
    turns: Sequence[CapturedTurn],
    *,
    session_id: str | None = None,
    block_size: int = 16,
    min_cacheable_tokens: int | None = None,
    ttl_seconds: int | None = None,
) -> SessionAnalysis:
    """Analyze an ordered sequence of captured turns in a session."""
    if block_size <= 0:
        raise ValueError("block_size must be positive")
    ordered = sorted(turns, key=lambda t: t.seq_num)
    resolved_session_id = session_id or (ordered[0].session_id if ordered else "default")

    # Pass 1: pairwise comparison against N-1
    reports: list[DivergenceReport] = []
    for idx in range(1, len(ordered)):
        reports.append(
            diff_turns(
                ordered[idx - 1],
                ordered[idx],
                block_size=block_size,
                min_cacheable_tokens=min_cacheable_tokens,
                ttl_seconds=ttl_seconds,
            )
        )

    # Pass 2: detect interleaved background requests returning to an earlier ancestor
    specific_eviction_causes = {
        RootCauseCode.CACHE_TTL_EXPIRED,
        RootCauseCode.MODEL_UNLOADED_EVICTION,
        RootCauseCode.RUNNER_OPTIONS_DRIFT,
        RootCauseCode.MODEL_SWITCH,
        RootCauseCode.PARALLEL_COLD_RACE,
    }
    for r_idx, report in enumerate(reports):
        turn_idx = r_idx + 1
        curr_turn = ordered[turn_idx]
        if (
            RootCauseCode.SYSTEM_PROMPT_SWAP not in report.root_causes
            or curr_turn.normalized_payload is None
        ):
            continue
        start_j = max(0, turn_idx - _ANCESTOR_LOOKBACK)
        for anc_idx in range(turn_idx - 2, start_j - 1, -1):
            anc_turn = ordered[anc_idx]
            if anc_turn.normalized_payload is None:
                continue
            if _system_matches(anc_turn.normalized_payload, curr_turn.normalized_payload):
                interleaved_seqs = [str(ordered[k].seq_num) for k in range(anc_idx + 1, turn_idx)]
                anc_diff = diff_turns(
                    anc_turn,
                    curr_turn,
                    block_size=block_size,
                    min_cacheable_tokens=min_cacheable_tokens,
                    ttl_seconds=ttl_seconds,
                )
                extra_causes = [
                    c
                    for c in anc_diff.root_causes
                    if c
                    not in (
                        RootCauseCode.NONE,
                        RootCauseCode.SYSTEM_PROMPT_SWAP,
                        RootCauseCode.SERVER_EVICTION_SUSPECTED,
                    )
                ]
                merged_causes = (RootCauseCode.INTERLEAVED_REQUEST_EVICTION, *extra_causes)
                evicted_tok = anc_diff.evicted_tokens
                if (
                    evicted_tok == 0
                    and anc_diff.alignment.first_divergent_byte is None
                    and not any(c in specific_eviction_causes for c in extra_causes)
                ):
                    prompt_tok = curr_turn.telemetry.prompt_tokens
                    cached_tok = curr_turn.telemetry.cached_tokens
                    if prompt_tok is not None and cached_tok is not None:
                        base_tok = min(anc_turn.telemetry.prompt_tokens or prompt_tok, prompt_tok)
                        evicted_tok = max(0, (base_tok // block_size) * block_size - cached_tok)
                reports[r_idx] = replace(
                    anc_diff,
                    root_causes=merged_causes,
                    summary=(
                        f"Returned to turn #{anc_turn.seq_num} system prompt after interleaved "
                        f"turn(s) #{', #'.join(interleaved_seqs)}."
                    ),
                    recommendation=(
                        "Route auxiliary background prompts (e.g., title generators or "
                        "summarizers) to a separate model slot/cache lane so they do not evict "
                        "the main conversation KV-cache."
                    ),
                    details=(
                        f"ancestor_turn=#{anc_turn.seq_num}",
                        f"interleaved_turns=#{', #'.join(interleaved_seqs)}",
                        *anc_diff.details,
                    ),
                    evicted_tokens=evicted_tok,
                )
                for mid_turn_idx in range(anc_idx + 1, turn_idx):
                    mid_r_idx = mid_turn_idx - 1
                    mid_rep = reports[mid_r_idx]
                    if RootCauseCode.SYSTEM_PROMPT_SWAP in mid_rep.root_causes:
                        reports[mid_r_idx] = replace(
                            mid_rep,
                            summary=(
                                f"Auxiliary request with different system prompt interrupted "
                                f"#{anc_turn.seq_num} -> #{curr_turn.seq_num}."
                            ),
                            recommendation=(
                                "Isolate auxiliary background requests onto a dedicated "
                                "cache lane/model instance to avoid evicting the primary prefix."
                            ),
                        )
                break

    # Aggregate prefix-reuse and backend metrics
    reused_total = 0
    comparable_prior_total = 0
    wasted_total = 0
    evicted_total = 0
    invalidated_blocks_total = 0
    cause_counter: Counter[RootCauseCode] = Counter()

    turns_by_seq = {t.seq_num: t for t in ordered}
    for r_idx, rep in enumerate(reports):
        ref_turn = (
            turns_by_seq.get(rep.compared_to_seq_num, ordered[r_idx])
            if rep.compared_to_seq_num is not None
            else ordered[r_idx]
        )
        is_evicted_turn = (
            rep.evicted_tokens > 0 or RootCauseCode.INTERLEAVED_REQUEST_EVICTION in rep.root_causes
        )
        ref_norm = ref_turn.normalized_payload
        if ref_norm is not None:
            ref_text = ref_norm.raw_prefix_bytes.decode("utf-8", errors="replace")
            ref_tokens = count_tokens(ref_text, model=ref_turn.model or None).count
            comparable_prior_total += ref_tokens
            if not is_evicted_turn:
                reused_tokens = min(rep.alignment.reusable_blocks * block_size, ref_tokens)
                reused_total += reused_tokens
        wasted_total += rep.alignment.wasted_recompute_tokens
        evicted_total += rep.evicted_tokens
        invalidated_blocks_total += rep.alignment.invalidated_blocks
        for code in rep.root_causes:
            if code is not RootCauseCode.NONE:
                cause_counter[code] += 1

    prefix_reuse_rate = (
        reused_total / comparable_prior_total if comparable_prior_total > 0 else None
    )

    backend_cached_sum = 0
    backend_prompt_sum = 0
    saw_backend_cache = False
    ttft_values: list[float] = []
    ttft_hits: list[float] = []
    ttft_misses: list[float] = []

    for turn in ordered:
        tel = turn.telemetry
        if tel.cached_tokens is not None and tel.prompt_tokens is not None:
            saw_backend_cache = True
            backend_cached_sum += tel.cached_tokens
            backend_prompt_sum += tel.prompt_tokens
        if turn.ttft_ms is not None:
            ttft_values.append(turn.ttft_ms)
            ratio = tel.cache_hit_ratio
            if ratio is not None:
                if ratio >= 0.5:
                    ttft_hits.append(turn.ttft_ms)
                else:
                    ttft_misses.append(turn.ttft_ms)

    backend_cached_out = backend_cached_sum if saw_backend_cache else None
    backend_prompt_out = backend_prompt_sum if saw_backend_cache else None
    backend_hit_rate = (
        backend_cached_sum / backend_prompt_sum
        if saw_backend_cache and backend_prompt_sum > 0
        else None
    )

    return SessionAnalysis(
        session_id=resolved_session_id,
        block_size=block_size,
        turn_count=len(ordered),
        analyzed_pairs=len(reports),
        prefix_reuse_rate=prefix_reuse_rate,
        reused_prefix_tokens=reused_total,
        comparable_prior_tokens=comparable_prior_total,
        wasted_recompute_tokens=wasted_total,
        invalidated_blocks=invalidated_blocks_total,
        backend_cached_tokens=backend_cached_out,
        backend_prompt_tokens=backend_prompt_out,
        backend_cache_hit_rate=backend_hit_rate,
        ttft_p50_ms=_percentile(ttft_values, 0.5),
        ttft_p95_ms=_percentile(ttft_values, 0.95),
        avg_ttft_hit_ms=(sum(ttft_hits) / len(ttft_hits)) if ttft_hits else None,
        avg_ttft_miss_ms=(sum(ttft_misses) / len(ttft_misses)) if ttft_misses else None,
        is_estimated=any(rep.alignment.is_estimated for rep in reports),
        root_cause_counts=tuple(cause_counter.most_common()),
        turn_reports=tuple(reports),
        healed_turns=sum(1 for t in ordered if t.healed),
        total_evicted_tokens=evicted_total,
        redacted_turns=sum(1 for t in ordered if t.redacted),
    )


__all__ = [
    "SessionAnalysis",
    "analyze_session",
    "compute_block_alignment",
    "diff_turns",
    "strip_volatile_patterns",
]
