"""Opt-in safe request normalizer (``--heal``) with Anthropic breakpoint preservation."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any

from kvseam.models import ProviderFormat, wire_json

_SUPPORTED_ENDPOINTS = ("/chat/completions", "/responses", "/messages", "/api/chat")
_OPENAI_CACHE_KEY_ENDPOINTS = ("/chat/completions", "/responses")
_VOLATILE_LABEL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?i)(\b(?:current\s+time|request\s+timestamp|timestamp|current\s+date|date)"
            r"\s*[:=]\s*['\"]?)"
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
            r"(['\"]?)"
        ),
        r"\1<TIMESTAMP>\2",
    ),
    (
        re.compile(
            r"(?i)(\b(?:current\s+time|request\s+timestamp|timestamp)"
            r"\s*[:=]\s*['\"]?)1\d{9}(?:\d{3})?(['\"]?)"
        ),
        r"\1<UNIX_TS>\2",
    ),
    (
        re.compile(
            r"(?i)(\b(?:current\s+time|request\s+timestamp|timestamp|current\s+date|date)"
            r"\s*[:=]\s*['\"]?)\d{4}-\d{2}-\d{2}(['\"]?)"
        ),
        r"\1<DATE>\2",
    ),
    (
        re.compile(
            r"(?i)(\b(?:current\s+time|request\s+timestamp|timestamp)"
            r"\s*[:=]\s*['\"]?)\d{2}:\d{2}:\d{2}(?:\.\d+)?(['\"]?)"
        ),
        r"\1<TIME>\2",
    ),
    (
        re.compile(
            r"(?i)(\b(?:request|trace|session|run)(?:[_-]|\s+)id\s*[:=]\s*['\"]?)"
            r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*(['\"]?)"
        ),
        r"\1<ID>\2",
    ),
)


@dataclass(frozen=True, slots=True)
class HealResult:
    """Result of running :func:`heal_request_body` on a raw HTTP request body."""

    body: bytes
    healed: bool
    actions: tuple[str, ...] = ()


def _sort_dict_keys_recursive(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _sort_dict_keys_recursive(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [_sort_dict_keys_recursive(item) for item in value]
    return value


def _tool_sort_key(tool: Any, fallback_index: int) -> tuple[int, str, int]:
    if not isinstance(tool, dict):
        return (2, "", fallback_index)
    fn = tool.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str):
        return (0, fn["name"], fallback_index)
    if isinstance(tool.get("name"), str):
        return (0, tool["name"], fallback_index)
    if isinstance(tool.get("type"), str):
        return (1, tool["type"], fallback_index)
    return (2, "", fallback_index)


def _is_supported_endpoint(endpoint: str) -> bool:
    if not endpoint:
        return True
    path = endpoint.split("?", 1)[0].rstrip("/").lower()
    return any(path.endswith(suffix) for suffix in _SUPPORTED_ENDPOINTS)


def _stabilize_volatile_text(text: str) -> tuple[str, bool]:
    if not text:
        return text, False
    updated = text
    for pattern, replacement in _VOLATILE_LABEL_PATTERNS:
        updated = pattern.sub(replacement, updated)
    return updated, updated != text


def _apply_volatile_system_heal(data: dict[str, Any]) -> bool:
    changed = False
    raw_sys = data.get("system")
    if isinstance(raw_sys, str):
        cleaned, did = _stabilize_volatile_text(raw_sys)
        if did:
            data["system"] = cleaned
            changed = True
    elif isinstance(raw_sys, list):
        new_sys: list[Any] = []
        for item in raw_sys:
            if isinstance(item, str):
                cleaned, did = _stabilize_volatile_text(item)
                changed = changed or did
                new_sys.append(cleaned)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                cleaned, did = _stabilize_volatile_text(item["text"])
                changed = changed or did
                new_item = dict(item)
                new_item["text"] = cleaned
                new_sys.append(new_item)
            else:
                new_sys.append(item)
        if changed:
            data["system"] = new_sys

    raw_instr = data.get("instructions")
    if isinstance(raw_instr, str):
        cleaned, did = _stabilize_volatile_text(raw_instr)
        if did:
            data["instructions"] = cleaned
            changed = True

    sys_inst = data.get("systemInstruction", data.get("system_instruction"))
    if isinstance(sys_inst, dict) and isinstance(sys_inst.get("parts"), list):
        inst_changed = False
        new_parts: list[Any] = []
        for part in sys_inst["parts"]:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                cleaned, did = _stabilize_volatile_text(part["text"])
                inst_changed = inst_changed or did
                new_part = dict(part)
                new_part["text"] = cleaned
                new_parts.append(new_part)
            else:
                new_parts.append(part)
        if inst_changed:
            key = "systemInstruction" if "systemInstruction" in data else "system_instruction"
            new_inst = dict(sys_inst)
            new_inst["parts"] = new_parts
            data[key] = new_inst
            changed = True

    raw_msgs = data.get("messages")
    if isinstance(raw_msgs, list):
        msgs_changed = False
        new_msgs = list(raw_msgs)
        for idx, msg in enumerate(raw_msgs):
            if not isinstance(msg, dict):
                break
            role = str(msg.get("role", ""))
            if role not in ("system", "developer"):
                break
            content = msg.get("content")
            if isinstance(content, str):
                cleaned, did = _stabilize_volatile_text(content)
                if did:
                    new_msg = dict(msg)
                    new_msg["content"] = cleaned
                    new_msgs[idx] = new_msg
                    msgs_changed = True
        if msgs_changed:
            data["messages"] = new_msgs
            changed = True
    return changed


def _is_openai_cache_key_target(endpoint: str, provider: ProviderFormat | None) -> bool:
    if provider in (ProviderFormat.OPENAI_CHAT, ProviderFormat.OPENAI_RESPONSES):
        return True
    if not endpoint:
        return False
    path = endpoint.split("?", 1)[0].rstrip("/").lower()
    return any(path.endswith(suffix) for suffix in _OPENAI_CACHE_KEY_ENDPOINTS)


def heal_request_body(
    raw_body: bytes,
    *,
    endpoint: str = "",
    provider: ProviderFormat | None = None,
    heal_tools: bool = True,
    heal_volatile_system: bool = False,
    pin_cache_key: str | None = None,
) -> HealResult:
    """Deterministically normalize tool ordering and schema key order.

    Strictly preserves Anthropic ``cache_control`` breakpoints:
    - If only the last tool carries ``cache_control``, transfers it to the new
      last tool after sorting.
    - If multiple tools or a mid-array tool carry ``cache_control``, skips tool
      sorting safely to preserve explicit cache breakpoint intent.
    - Preserves special fields such as ``mcp_toolset``, ``computer_use``,
      ``strict``, ``defer_loading``, and ``input_examples`` intact.

    Optional surgical extensions (disabled by default):
    - ``heal_volatile_system``: stabilize volatile header lines inside system prompts.
    - ``pin_cache_key``: inject/pin ``prompt_cache_key`` on OpenAI Chat/Responses.
    """
    if not raw_body or not _is_supported_endpoint(endpoint):
        return HealResult(body=raw_body, healed=False, actions=())

    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HealResult(body=raw_body, healed=False, actions=())

    if not isinstance(data, dict):
        return HealResult(body=raw_body, healed=False, actions=())

    actions: list[str] = []
    changed = False
    new_data = dict(data)
    raw_tools = data.get("tools")
    tools: list[Any] | None = (
        [copy.deepcopy(t) for t in raw_tools] if isinstance(raw_tools, list) and raw_tools else None
    )

    if heal_tools and tools is not None:
        # 1. Canonicalize JSON Schema key order ONLY inside parameters / input_schema.
        schema_canon_count = 0
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            fn = tool.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("parameters"), dict):
                orig = wire_json(fn["parameters"])
                sorted_params = _sort_dict_keys_recursive(fn["parameters"])
                if wire_json(sorted_params) != orig:
                    fn["parameters"] = sorted_params
                    schema_canon_count += 1
            elif isinstance(tool.get("parameters"), dict):
                orig = wire_json(tool["parameters"])
                sorted_params = _sort_dict_keys_recursive(tool["parameters"])
                if wire_json(sorted_params) != orig:
                    tool["parameters"] = sorted_params
                    schema_canon_count += 1
            if isinstance(tool.get("input_schema"), dict):
                orig = wire_json(tool["input_schema"])
                sorted_schema = _sort_dict_keys_recursive(tool["input_schema"])
                if wire_json(sorted_schema) != orig:
                    tool["input_schema"] = sorted_schema
                    schema_canon_count += 1

        if schema_canon_count > 0:
            changed = True
            actions.append(f"canonicalized_tool_schemas:{schema_canon_count}")

        # 2. Deterministically sort tools[] with strict Anthropic cache_control safety.
        breakpoint_indices = [
            idx
            for idx, tool in enumerate(tools)
            if isinstance(tool, dict) and tool.get("cache_control") is not None
        ]
        can_sort = True
        trailing_breakpoint: Any = None
        if len(breakpoint_indices) > 1:
            can_sort = False
            actions.append("skipped_tool_sort:multiple_cache_breakpoints")
        elif len(breakpoint_indices) == 1:
            bp_idx = breakpoint_indices[0]
            if bp_idx != len(tools) - 1:
                can_sort = False
                actions.append("skipped_tool_sort:mid_array_cache_breakpoint")
            else:
                trailing_breakpoint = tools[bp_idx].pop("cache_control")

        if can_sort and len(tools) > 1:
            indexed = list(enumerate(tools))
            sorted_indexed = sorted(indexed, key=lambda pair: _tool_sort_key(pair[1], pair[0]))
            order_changed = [pair[0] for pair in sorted_indexed] != list(range(len(tools)))
            tools = [pair[1] for pair in sorted_indexed]
            if trailing_breakpoint is not None and isinstance(tools[-1], dict):
                tools[-1]["cache_control"] = trailing_breakpoint
                if order_changed:
                    actions.append("preserved_anthropic_tool_breakpoint")
            if order_changed:
                changed = True
                actions.append("sorted_tools")
        elif trailing_breakpoint is not None and isinstance(tools[-1], dict):
            tools[-1]["cache_control"] = trailing_breakpoint

        new_data["tools"] = tools

    # 3. Optional surgical extension: stabilize volatile system header lines.
    if heal_volatile_system and _apply_volatile_system_heal(new_data):
        changed = True
        actions.append("stabilized_volatile_system")

    # 4. Optional surgical extension: pin OpenAI prompt_cache_key.
    if (
        pin_cache_key is not None
        and pin_cache_key != ""
        and _is_openai_cache_key_target(endpoint, provider)
        and new_data.get("prompt_cache_key") != pin_cache_key
    ):
        new_data["prompt_cache_key"] = pin_cache_key
        changed = True
        actions.append("pinned_cache_key")

    if not changed:
        return HealResult(body=raw_body, healed=False, actions=tuple(actions))

    healed_bytes = wire_json(new_data).encode("utf-8")
    return HealResult(body=healed_bytes, healed=True, actions=tuple(actions))


__all__ = ["HealResult", "heal_request_body"]
