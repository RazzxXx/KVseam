"""Opt-in safe request normalizer (``--heal``) with Anthropic breakpoint preservation."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any

from toknix.models import ProviderFormat, wire_json

_SUPPORTED_ENDPOINTS = ("/chat/completions", "/responses", "/messages", "/api/chat")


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


def heal_request_body(
    raw_body: bytes,
    *,
    endpoint: str = "",
    provider: ProviderFormat | None = None,
) -> HealResult:
    """Deterministically normalize tool ordering and schema key order.

    Strictly preserves Anthropic ``cache_control`` breakpoints:
    - If only the last tool carries ``cache_control``, transfers it to the new
      last tool after sorting.
    - If multiple tools or a mid-array tool carry ``cache_control``, skips tool
      sorting safely to preserve explicit cache breakpoint intent.
    - Preserves special fields such as ``mcp_toolset``, ``computer_use``,
      ``strict``, ``defer_loading``, and ``input_examples`` intact.
    """
    if not raw_body or not _is_supported_endpoint(endpoint):
        return HealResult(body=raw_body, healed=False, actions=())

    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HealResult(body=raw_body, healed=False, actions=())

    if not isinstance(data, dict):
        return HealResult(body=raw_body, healed=False, actions=())

    _ = provider
    raw_tools = data.get("tools")
    if not isinstance(raw_tools, list) or not raw_tools:
        return HealResult(body=raw_body, healed=False, actions=())

    actions: list[str] = []
    changed = False
    new_data = dict(data)
    tools: list[Any] = [copy.deepcopy(t) for t in raw_tools]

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

    if not changed:
        return HealResult(body=raw_body, healed=False, actions=tuple(actions))

    new_data["tools"] = tools
    healed_bytes = wire_json(new_data).encode("utf-8")
    return HealResult(body=healed_bytes, healed=True, actions=tuple(actions))


__all__ = ["HealResult", "heal_request_body"]
