"""Fault-tolerant parsers and SSE telemetry accumulator for supported providers."""

from __future__ import annotations

import codecs
import json
import re
from typing import Any

from kvseam.models.types import (
    CacheBreakpoint,
    CacheTelemetry,
    NormalizedMessage,
    NormalizedPayload,
    ProviderFormat,
    SystemBlock,
    TokenCountMode,
    ToolSpec,
    canonical_json,
    sha256_hex,
    wire_json,
)

_SYSTEM_ROLES = frozenset({"system", "developer"})
_GEMINI_MODEL_RE = re.compile(r"/models/([^/:?#]+):(?:stream)?generatecontent\b", re.IGNORECASE)
_RESPONSES_CONTENT_EVENTS = frozenset(
    {
        "response.output_text.delta",
        "response.function_call_arguments.delta",
        "response.reasoning_summary_text.delta",
    }
)


def _as_non_neg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _extract_cache_control(obj: Any) -> str | None:
    if isinstance(obj, dict):
        cc = obj.get("cache_control")
        if isinstance(cc, dict) and isinstance(cc.get("type"), str):
            return cc["type"]
        if isinstance(cc, str):
            return cc
    return None


def _content_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return canonical_json(value)


def _extract_system_blocks_from_value(value: Any, start_index: int) -> list[SystemBlock]:
    blocks: list[SystemBlock] = []
    if isinstance(value, str):
        blocks.append(
            SystemBlock(
                index=start_index,
                text=value,
                cache_control=None,
                sha256=sha256_hex(value),
            )
        )
    elif isinstance(value, list):
        for offset, item in enumerate(value):
            if isinstance(item, str):
                text = item
                cc = None
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str) and set(item.keys()) <= {
                    "type",
                    "text",
                    "cache_control",
                }:
                    text = item["text"]
                else:
                    text = canonical_json(item)
                cc = _extract_cache_control(item)
            else:
                text = canonical_json(item)
                cc = None
            blocks.append(
                SystemBlock(
                    index=start_index + offset,
                    text=text,
                    cache_control=cc,
                    sha256=sha256_hex(text),
                )
            )
    elif value is not None:
        text = canonical_json(value)
        blocks.append(
            SystemBlock(
                index=start_index,
                text=text,
                cache_control=None,
                sha256=sha256_hex(text),
            )
        )
    return blocks


def _as_non_neg_ms_from_ns(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value) / 1_000_000.0


def _extract_cached_tokens_from_usage(usage: dict[str, Any]) -> int | None:
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        val = _as_non_neg_int(details.get("cached_tokens"))
        if val is not None:
            return val
    input_details = usage.get("input_tokens_details")
    if isinstance(input_details, dict):
        val = _as_non_neg_int(input_details.get("cached_tokens"))
        if val is not None:
            return val
    return _as_non_neg_int(usage.get("prompt_cache_hit_tokens"))


def _make_tool_spec(
    index: int,
    name: str,
    description: str,
    parameters: Any,
) -> ToolSpec:
    params_obj = parameters if parameters is not None else {}
    params_canonical = canonical_json(params_obj)
    params_raw = wire_json(params_obj)
    schema_payload = canonical_json(
        {
            "description": description,
            "name": name,
            "parameters": params_canonical,
        }
    )
    raw_schema_payload = wire_json(
        {
            "name": name,
            "description": description,
            "parameters": params_raw,
        }
    )
    return ToolSpec(
        name=name,
        index=index,
        description=description,
        parameters_canonical_json=params_canonical,
        schema_hash=sha256_hex(schema_payload),
        parameters_raw_json=params_raw,
        raw_schema_hash=sha256_hex(raw_schema_payload),
    )


def _parse_tools_openai_like(data: dict[str, Any]) -> list[ToolSpec]:
    tools: list[ToolSpec] = []
    raw_tools = data.get("tools")
    if isinstance(raw_tools, list):
        for item in raw_tools:
            if not isinstance(item, dict):
                continue
            idx = len(tools)
            fn = item.get("function")
            if isinstance(fn, dict):
                name = str(fn.get("name", ""))
                desc = str(fn.get("description", ""))
                params = fn.get("parameters", {})
                tools.append(_make_tool_spec(idx, name, desc, params))
            elif "name" in item:
                name = str(item.get("name", ""))
                desc = str(item.get("description", ""))
                params = item.get("parameters", item.get("input_schema", {}))
                tools.append(_make_tool_spec(idx, name, desc, params))
            else:
                name = str(item.get("type", "unknown_tool"))
                desc = str(item.get("description", ""))
                params = {k: v for k, v in item.items() if k not in {"type", "description"}}
                tools.append(_make_tool_spec(idx, name, desc, params))
    raw_functions = data.get("functions")
    if isinstance(raw_functions, list):
        for item in raw_functions:
            if not isinstance(item, dict):
                continue
            idx = len(tools)
            name = str(item.get("name", ""))
            desc = str(item.get("description", ""))
            params = item.get("parameters", {})
            tools.append(_make_tool_spec(idx, name, desc, params))
    return tools


def _parse_tools_anthropic(data: dict[str, Any]) -> list[ToolSpec]:
    tools: list[ToolSpec] = []
    raw_tools = data.get("tools")
    if not isinstance(raw_tools, list):
        return tools
    for item in raw_tools:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", item.get("type", "")))
        desc = str(item.get("description", ""))
        params = item.get("input_schema")
        if params is None:
            params = {
                k: v for k, v in item.items() if k not in {"name", "description", "input_schema"}
            }
        tools.append(_make_tool_spec(len(tools), name, desc, params))
    return tools


def _message_content_for_openai_like(item: dict[str, Any]) -> str:
    content = _content_to_text(item.get("content"))
    extras: dict[str, Any] = {}
    if item.get("tool_calls") is not None:
        extras["tool_calls"] = item["tool_calls"]
    if item.get("function_call") is not None:
        extras["function_call"] = item["function_call"]
    if item.get("images") is not None:
        extras["images"] = item["images"]
    if extras:
        return canonical_json({"content": content, **extras})
    return content


def _make_message(
    index: int,
    role: str,
    content: str,
    name: str | None = None,
    tool_call_id: str | None = None,
) -> NormalizedMessage:
    return NormalizedMessage(
        index=index,
        role=role,
        content=content,
        content_hash=sha256_hex(content),
        name=name,
        tool_call_id=tool_call_id,
    )


def _split_leading_system_messages(
    raw_messages: Any,
    *,
    system_roles: frozenset[str],
    system_start_index: int,
) -> tuple[list[SystemBlock], list[NormalizedMessage]]:
    system_blocks: list[SystemBlock] = []
    messages: list[NormalizedMessage] = []
    if not isinstance(raw_messages, list):
        return system_blocks, messages

    in_leading_system = True
    for item in raw_messages:
        if not isinstance(item, dict):
            in_leading_system = False
            messages.append(_make_message(len(messages), "user", _content_to_text(item)))
            continue
        role = str(item.get("role", ""))
        if in_leading_system and role in system_roles:
            raw_content = item.get("content")
            extracted = _extract_system_blocks_from_value(
                raw_content if raw_content is not None else "",
                system_start_index + len(system_blocks),
            )
            system_blocks.extend(extracted)
            continue

        in_leading_system = False
        name_val = item.get("name", item.get("tool_name"))
        name = None if name_val is None else str(name_val)
        tc_val = item.get("tool_call_id")
        tool_call_id = None if tc_val is None else str(tc_val)
        content = _message_content_for_openai_like(item)
        messages.append(_make_message(len(messages), role, content, name, tool_call_id))

    return system_blocks, messages


def _parse_openai_responses(
    data: dict[str, Any],
) -> tuple[list[SystemBlock], list[ToolSpec], list[NormalizedMessage]]:
    system_blocks: list[SystemBlock] = []
    if isinstance(data.get("instructions"), str):
        system_blocks.extend(_extract_system_blocks_from_value(data["instructions"], 0))

    tools = _parse_tools_openai_like(data)
    messages: list[NormalizedMessage] = []
    raw_input = data.get("input")

    if isinstance(raw_input, str):
        messages.append(_make_message(0, "user", raw_input))
    elif isinstance(raw_input, list):
        in_leading_system = True
        for item in raw_input:
            if isinstance(item, str):
                in_leading_system = False
                messages.append(_make_message(len(messages), "user", item))
                continue
            if not isinstance(item, dict):
                in_leading_system = False
                messages.append(_make_message(len(messages), "user", canonical_json(item)))
                continue

            item_type = item.get("type")
            role = str(item.get("role", ""))
            if in_leading_system and role in _SYSTEM_ROLES and item_type in (None, "message"):
                system_blocks.extend(
                    _extract_system_blocks_from_value(
                        item.get("content", ""),
                        len(system_blocks),
                    )
                )
                continue

            in_leading_system = False
            if item_type == "function_call":
                call_id = None if item.get("call_id") is None else str(item["call_id"])
                name = None if item.get("name") is None else str(item["name"])
                content = canonical_json(
                    {
                        "arguments": item.get("arguments", ""),
                        "call_id": call_id,
                        "name": name,
                        "type": "function_call",
                    }
                )
                messages.append(_make_message(len(messages), "assistant", content, name, call_id))
            elif item_type == "function_call_output":
                call_id = None if item.get("call_id") is None else str(item["call_id"])
                output = item.get("output", "")
                content = output if isinstance(output, str) else canonical_json(output)
                messages.append(_make_message(len(messages), "tool", content, None, call_id))
            else:
                effective_role = role or str(item_type or "user")
                name_val = item.get("name")
                name = None if name_val is None else str(name_val)
                tc_val = item.get("tool_call_id", item.get("call_id"))
                tool_call_id = None if tc_val is None else str(tc_val)
                content = _content_to_text(item.get("content", item))
                messages.append(
                    _make_message(len(messages), effective_role, content, name, tool_call_id)
                )

    return system_blocks, tools, messages


def _parse_anthropic_messages(
    data: dict[str, Any],
) -> tuple[list[SystemBlock], list[ToolSpec], list[NormalizedMessage]]:
    system_blocks: list[SystemBlock] = []
    if "system" in data and data["system"] is not None:
        system_blocks = _extract_system_blocks_from_value(data["system"], 0)
    tools = _parse_tools_anthropic(data)
    messages: list[NormalizedMessage] = []
    raw_messages = data.get("messages")
    if isinstance(raw_messages, list):
        for item in raw_messages:
            if not isinstance(item, dict):
                messages.append(_make_message(len(messages), "user", _content_to_text(item)))
                continue
            role = str(item.get("role", ""))
            content = _content_to_text(item.get("content"))
            name = None if item.get("name") is None else str(item["name"])
            tc_val = item.get("tool_call_id")
            tool_call_id = None if tc_val is None else str(tc_val)
            messages.append(_make_message(len(messages), role, content, name, tool_call_id))
    return system_blocks, tools, messages


def _extract_gemini_model_from_endpoint(endpoint: str) -> str:
    match = _GEMINI_MODEL_RE.search(endpoint.split("?", 1)[0])
    return match.group(1) if match else ""


def _parse_gemini_generate(
    data: dict[str, Any],
) -> tuple[list[SystemBlock], list[ToolSpec], list[NormalizedMessage]]:
    system_blocks: list[SystemBlock] = []
    sys_inst = data.get("systemInstruction")
    if sys_inst is None:
        sys_inst = data.get("system_instruction")
    if isinstance(sys_inst, str):
        system_blocks.extend(_extract_system_blocks_from_value(sys_inst, 0))
    elif isinstance(sys_inst, dict):
        parts = sys_inst.get("parts")
        if isinstance(parts, list):
            texts: list[str] = []
            for part in parts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                else:
                    texts.append(canonical_json(part))
            system_blocks.extend(_extract_system_blocks_from_value(texts, 0))
        elif isinstance(sys_inst.get("text"), str):
            system_blocks.extend(_extract_system_blocks_from_value(sys_inst["text"], 0))
        else:
            system_blocks.extend(_extract_system_blocks_from_value(sys_inst, 0))

    tools: list[ToolSpec] = []
    raw_tools = data.get("tools")
    if isinstance(raw_tools, list):
        for entry in raw_tools:
            if not isinstance(entry, dict):
                continue
            decls = entry.get("functionDeclarations")
            if decls is None:
                decls = entry.get("function_declarations")
            if isinstance(decls, list):
                for decl in decls:
                    if not isinstance(decl, dict):
                        continue
                    name = str(decl.get("name", ""))
                    desc = str(decl.get("description", ""))
                    params = decl.get("parameters")
                    if params is None:
                        params = decl.get("parametersJsonSchema", {})
                    tools.append(_make_tool_spec(len(tools), name, desc, params))
            else:
                builtin_name = next(iter(entry.keys()), "builtin_tool")
                tools.append(_make_tool_spec(len(tools), str(builtin_name), "", entry))

    messages: list[NormalizedMessage] = []
    raw_contents = data.get("contents")
    if isinstance(raw_contents, list):
        for item in raw_contents:
            if not isinstance(item, dict):
                messages.append(_make_message(len(messages), "user", _content_to_text(item)))
                continue
            role = str(item.get("role", "user"))
            parts = item.get("parts")
            if isinstance(parts, list):
                if (
                    len(parts) == 1
                    and isinstance(parts[0], dict)
                    and "text" in parts[0]
                    and len(parts[0]) == 1
                ):
                    content = _content_to_text(parts[0]["text"])
                else:
                    content = canonical_json(parts)
            else:
                content = _content_to_text(item.get("content"))
            messages.append(_make_message(len(messages), role, content))
    return system_blocks, tools, messages


def _breakpoint_from_cache_control(location: str, cc: Any) -> CacheBreakpoint | None:
    if isinstance(cc, dict):
        cache_type = str(cc.get("type", "ephemeral"))
        ttl = str(cc.get("ttl", "5m"))
        return CacheBreakpoint(location=location, cache_type=cache_type, ttl=ttl)
    if isinstance(cc, str) and cc:
        return CacheBreakpoint(location=location, cache_type=cc, ttl="5m")
    return None


def _extract_cache_breakpoints(
    data: dict[str, Any],
    provider: ProviderFormat,
) -> tuple[tuple[CacheBreakpoint, ...], int]:
    if provider is not ProviderFormat.ANTHROPIC_MESSAGES:
        return (), 0

    breakpoints: list[CacheBreakpoint] = []
    has_top_level = False
    top_bp = _breakpoint_from_cache_control("top_level", data.get("cache_control"))
    if top_bp is not None:
        breakpoints.append(top_bp)
        has_top_level = True

    raw_tools = data.get("tools")
    if isinstance(raw_tools, list):
        for idx, tool in enumerate(raw_tools):
            if isinstance(tool, dict):
                bp = _breakpoint_from_cache_control(f"tools[{idx}]", tool.get("cache_control"))
                if bp is not None:
                    breakpoints.append(bp)

    raw_system = data.get("system")
    if isinstance(raw_system, list):
        for idx, block in enumerate(raw_system):
            if isinstance(block, dict):
                bp = _breakpoint_from_cache_control(f"system[{idx}]", block.get("cache_control"))
                if bp is not None:
                    breakpoints.append(bp)

    last_msg_bp_pos: tuple[int, int] | None = None
    tool_result_positions: list[tuple[int, int]] = []
    raw_messages = data.get("messages")
    if isinstance(raw_messages, list):
        for m_idx, msg in enumerate(raw_messages):
            if not isinstance(msg, dict):
                continue
            msg_bp = _breakpoint_from_cache_control(f"messages[{m_idx}]", msg.get("cache_control"))
            if msg_bp is not None:
                breakpoints.append(msg_bp)
                last_msg_bp_pos = (m_idx, 10**9)
            content = msg.get("content")
            if isinstance(content, list):
                for p_idx, part in enumerate(content):
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "tool_result":
                        tool_result_positions.append((m_idx, p_idx))
                    part_bp = _breakpoint_from_cache_control(
                        f"messages[{m_idx}].content[{p_idx}]",
                        part.get("cache_control"),
                    )
                    if part_bp is not None:
                        breakpoints.append(part_bp)
                        last_msg_bp_pos = (m_idx, p_idx)

    uncached_tool_results = 0
    if not has_top_level and tool_result_positions:
        if last_msg_bp_pos is None:
            uncached_tool_results = len(tool_result_positions)
        else:
            uncached_tool_results = sum(1 for pos in tool_result_positions if pos > last_msg_bp_pos)

    return tuple(breakpoints), uncached_tool_results


def _extract_runtime_options(
    data: dict[str, Any],
    provider: ProviderFormat,
) -> tuple[tuple[str, str], ...]:
    opts: dict[str, str] = {}
    if provider is ProviderFormat.OLLAMA_CHAT:
        raw_options = data.get("options")
        if isinstance(raw_options, dict):
            if raw_options.get("num_ctx") is not None:
                opts["options.num_ctx"] = canonical_json(raw_options["num_ctx"])
            if raw_options.get("num_gpu") is not None:
                opts["options.num_gpu"] = canonical_json(raw_options["num_gpu"])
        if data.get("keep_alive") is not None:
            opts["keep_alive"] = canonical_json(data["keep_alive"])
        if data.get("cache_prompt") is not None:
            opts["cache_prompt"] = canonical_json(data["cache_prompt"])
        if data.get("id_slot") is not None:
            opts["id_slot"] = canonical_json(data["id_slot"])
        if data.get("cache_salt") is not None:
            opts["cache_salt"] = canonical_json(data["cache_salt"])
    elif provider is ProviderFormat.ANTHROPIC_MESSAGES:
        if data.get("tool_choice") is not None:
            opts["tool_choice"] = canonical_json(data["tool_choice"])
        if data.get("thinking") is not None:
            opts["thinking"] = canonical_json(data["thinking"])
        if data.get("effort") is not None:
            opts["effort"] = canonical_json(data["effort"])
        if data.get("speed") is not None:
            opts["speed"] = canonical_json(data["speed"])
        out_cfg = data.get("output_config")
        if isinstance(out_cfg, dict) and out_cfg.get("effort") is not None:
            opts["output_config.effort"] = canonical_json(out_cfg["effort"])
    elif provider in (ProviderFormat.OPENAI_CHAT, ProviderFormat.OPENAI_RESPONSES):
        if data.get("tool_choice") is not None:
            opts["tool_choice"] = canonical_json(data["tool_choice"])
        if data.get("response_format") is not None:
            opts["response_format_hash"] = sha256_hex(canonical_json(data["response_format"]))
        if data.get("prompt_cache_key") is not None:
            opts["prompt_cache_key"] = canonical_json(data["prompt_cache_key"])
        if data.get("prompt_cache_retention") is not None:
            opts["prompt_cache_retention"] = canonical_json(data["prompt_cache_retention"])
        if data.get("prompt_cache_options") is not None:
            opts["prompt_cache_options"] = canonical_json(data["prompt_cache_options"])
        if data.get("cache_prompt") is not None:
            opts["cache_prompt"] = canonical_json(data["cache_prompt"])
        if data.get("id_slot") is not None:
            opts["id_slot"] = canonical_json(data["id_slot"])
        if data.get("cache_salt") is not None:
            opts["cache_salt"] = canonical_json(data["cache_salt"])
        if (
            provider is ProviderFormat.OPENAI_RESPONSES
            and data.get("previous_response_id") is not None
        ):
            opts["previous_response_id"] = canonical_json(data["previous_response_id"])
    elif provider is ProviderFormat.GEMINI_GENERATE:
        cached_content = data.get("cachedContent", data.get("cached_content"))
        if cached_content is not None:
            opts["cached_content"] = canonical_json(cached_content)
        tool_config = data.get("toolConfig", data.get("tool_config"))
        if tool_config is not None:
            opts["tool_config"] = canonical_json(tool_config)
    else:
        if data.get("cache_prompt") is not None:
            opts["cache_prompt"] = canonical_json(data["cache_prompt"])
        if data.get("id_slot") is not None:
            opts["id_slot"] = canonical_json(data["id_slot"])
        if data.get("cache_salt") is not None:
            opts["cache_salt"] = canonical_json(data["cache_salt"])
    return tuple(sorted(opts.items()))


def _detect_cache_control(data: dict[str, Any], system_blocks: tuple[SystemBlock, ...]) -> bool:
    if data.get("cache_control") is not None:
        return True
    if any(block.cache_control for block in system_blocks):
        return True
    raw_tools = data.get("tools")
    if isinstance(raw_tools, list) and any(
        isinstance(t, dict) and t.get("cache_control") is not None for t in raw_tools
    ):
        return True
    raw_messages = data.get("messages")
    if isinstance(raw_messages, list):
        for msg in raw_messages:
            if not isinstance(msg, dict):
                continue
            if msg.get("cache_control") is not None:
                return True
            content = msg.get("content")
            if isinstance(content, list) and any(
                isinstance(part, dict) and part.get("cache_control") is not None for part in content
            ):
                return True
    return False


def build_raw_prefix_bytes(
    system_blocks: tuple[SystemBlock, ...] | list[SystemBlock],
    tools: tuple[ToolSpec, ...] | list[ToolSpec],
    messages: tuple[NormalizedMessage, ...] | list[NormalizedMessage],
    *,
    provider: ProviderFormat = ProviderFormat.UNKNOWN,
) -> bytes:
    """Serialize normalized components in strict KV-cache prefix order.

    Anthropic builds prefixes as ``tools -> system -> messages``. All other
    supported providers serialize as ``system -> tools -> messages``.
    """
    sys_lines = [
        "SYS:"
        + canonical_json(
            {
                "cache_control": block.cache_control,
                "text": block.text,
            }
        )
        + "\n"
        for block in system_blocks
    ]
    tool_lines = [
        "TOOL:"
        + wire_json(
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters_raw_json or tool.parameters_canonical_json,
            }
        )
        + "\n"
        for tool in tools
    ]
    msg_lines = [
        "MSG:"
        + canonical_json(
            {
                "content": msg.content,
                "name": msg.name,
                "role": msg.role,
                "tool_call_id": msg.tool_call_id,
            }
        )
        + "\n"
        for msg in messages
    ]
    if provider is ProviderFormat.ANTHROPIC_MESSAGES:
        return "".join([*tool_lines, *sys_lines, *msg_lines]).encode("utf-8")
    return "".join([*sys_lines, *tool_lines, *msg_lines]).encode("utf-8")


def detect_provider(endpoint: str, payload: dict[str, Any] | None = None) -> ProviderFormat:
    """Detect provider payload format from HTTP endpoint, falling back to shape."""
    path = endpoint.split("?", 1)[0].rstrip("/").lower()
    if path.endswith("/chat/completions"):
        return ProviderFormat.OPENAI_CHAT
    if path.endswith("/responses"):
        return ProviderFormat.OPENAI_RESPONSES
    if path.endswith("/messages"):
        return ProviderFormat.ANTHROPIC_MESSAGES
    if path.endswith("/api/chat"):
        return ProviderFormat.OLLAMA_CHAT
    if path.endswith(":generatecontent") or path.endswith(":streamgeneratecontent"):
        return ProviderFormat.GEMINI_GENERATE

    if not isinstance(payload, dict):
        return ProviderFormat.UNKNOWN

    if "contents" in payload and "messages" not in payload:
        return ProviderFormat.GEMINI_GENERATE

    raw_system = payload.get("system")
    has_anthropic_system = isinstance(raw_system, list) and any(
        isinstance(entry, dict) and "cache_control" in entry for entry in raw_system
    )
    if "anthropic_version" in payload or has_anthropic_system:
        return ProviderFormat.ANTHROPIC_MESSAGES
    if "input" in payload and ("instructions" in payload or "messages" not in payload):
        return ProviderFormat.OPENAI_RESPONSES
    if "messages" in payload:
        if "keep_alive" in payload or isinstance(payload.get("options"), dict):
            return ProviderFormat.OLLAMA_CHAT
        if isinstance(raw_system, str):
            if "max_tokens" in payload:
                return ProviderFormat.ANTHROPIC_MESSAGES
            return ProviderFormat.OLLAMA_CHAT
        return ProviderFormat.OPENAI_CHAT
    return ProviderFormat.UNKNOWN


def _fallback_payload(
    raw_bytes: bytes,
    endpoint: str,
    provider: ProviderFormat | None,
    warning: str,
) -> NormalizedPayload:
    return NormalizedPayload(
        provider=provider if provider is not None else detect_provider(endpoint),
        model="",
        system_blocks=(),
        tools=(),
        messages=(),
        raw_prefix_bytes=raw_bytes,
        prefix_hash=sha256_hex(raw_bytes),
        parse_warnings=(warning,),
    )


def parse_request_payload(
    raw_bytes: bytes,
    endpoint: str = "",
    provider: ProviderFormat | None = None,
) -> NormalizedPayload:
    """Parse an LLM request payload into a deterministic :class:`NormalizedPayload`.

    Fault-tolerant: never raises on malformed, empty, or non-JSON bodies.
    """
    if not raw_bytes:
        return _fallback_payload(raw_bytes, endpoint, provider, "empty_request_body")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return _fallback_payload(raw_bytes, endpoint, provider, "invalid_utf8_body")

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return _fallback_payload(raw_bytes, endpoint, provider, "invalid_json_body")

    if not isinstance(data, dict):
        return _fallback_payload(
            raw_bytes,
            endpoint,
            provider,
            f"non_object_json_root:{type(data).__name__}",
        )

    resolved_provider = provider if provider is not None else detect_provider(endpoint, data)
    model = data["model"] if isinstance(data.get("model"), str) else ""
    if not model and resolved_provider is ProviderFormat.GEMINI_GENERATE:
        model = _extract_gemini_model_from_endpoint(endpoint)
    warnings: list[str] = []

    if resolved_provider is ProviderFormat.OPENAI_CHAT:
        system_blocks, messages = _split_leading_system_messages(
            data.get("messages"),
            system_roles=_SYSTEM_ROLES,
            system_start_index=0,
        )
        tools = _parse_tools_openai_like(data)
    elif resolved_provider is ProviderFormat.OPENAI_RESPONSES:
        system_blocks, tools, messages = _parse_openai_responses(data)
    elif resolved_provider is ProviderFormat.ANTHROPIC_MESSAGES:
        system_blocks, tools, messages = _parse_anthropic_messages(data)
    elif resolved_provider is ProviderFormat.GEMINI_GENERATE:
        system_blocks, tools, messages = _parse_gemini_generate(data)
    elif resolved_provider is ProviderFormat.OLLAMA_CHAT:
        system_blocks = (
            _extract_system_blocks_from_value(data["system"], 0)
            if isinstance(data.get("system"), str)
            else []
        )
        msg_sys, messages = _split_leading_system_messages(
            data.get("messages"),
            system_roles=frozenset({"system"}),
            system_start_index=len(system_blocks),
        )
        system_blocks.extend(msg_sys)
        tools = _parse_tools_openai_like(data)
    else:
        warnings.append("unknown_provider_format")
        system_blocks = (
            _extract_system_blocks_from_value(data["system"], 0)
            if data.get("system") is not None
            else []
        )
        msg_sys, messages = _split_leading_system_messages(
            data.get("messages"),
            system_roles=_SYSTEM_ROLES,
            system_start_index=len(system_blocks),
        )
        system_blocks.extend(msg_sys)
        tools = _parse_tools_openai_like(data)

    sys_tuple = tuple(system_blocks)
    tools_tuple = tuple(tools)
    msgs_tuple = tuple(messages)
    raw_prefix = build_raw_prefix_bytes(
        sys_tuple,
        tools_tuple,
        msgs_tuple,
        provider=resolved_provider,
    )
    runtime_options = _extract_runtime_options(data, resolved_provider)
    has_cache_control = _detect_cache_control(data, sys_tuple)
    cache_breakpoints, uncached_tool_results = _extract_cache_breakpoints(data, resolved_provider)

    return NormalizedPayload(
        provider=resolved_provider,
        model=model,
        system_blocks=sys_tuple,
        tools=tools_tuple,
        messages=msgs_tuple,
        raw_prefix_bytes=raw_prefix,
        prefix_hash=sha256_hex(raw_prefix),
        parse_warnings=tuple(warnings),
        runtime_options=runtime_options,
        has_cache_control=has_cache_control,
        cache_breakpoints=cache_breakpoints,
        uncached_trailing_tool_results=uncached_tool_results,
    )


def _extract_from_openai_chat_obj(data: dict[str, Any]) -> CacheTelemetry | None:
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
    timings = data.get("timings") if isinstance(data.get("timings"), dict) else None

    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    completion_tokens: int | None = None
    raw_parts: dict[str, Any] = {}

    if usage is not None:
        raw_parts["usage"] = usage
        prompt_tokens = _as_non_neg_int(usage.get("prompt_tokens"))
        completion_tokens = _as_non_neg_int(usage.get("completion_tokens"))
        cached_tokens = _extract_cached_tokens_from_usage(usage)

    if timings is not None:
        raw_parts["timings"] = timings
        cache_n = _as_non_neg_int(timings.get("cache_n"))
        prompt_n = _as_non_neg_int(timings.get("prompt_n"))
        predicted_n = _as_non_neg_int(timings.get("predicted_n"))
        if cached_tokens is None and cache_n is not None:
            cached_tokens = cache_n
        if prompt_tokens is None and (cache_n is not None or prompt_n is not None):
            prompt_tokens = (cache_n or 0) + (prompt_n or 0)
        if completion_tokens is None and predicted_n is not None:
            completion_tokens = predicted_n

    if prompt_tokens is None and cached_tokens is None and completion_tokens is None:
        return None
    return CacheTelemetry(
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        cache_creation_tokens=None,
        completion_tokens=completion_tokens,
        token_count_mode=TokenCountMode.BACKEND_REPORTED,
        raw_usage_json=canonical_json(raw_parts),
    )


def _extract_from_openai_responses_obj(data: dict[str, Any]) -> CacheTelemetry | None:
    response_obj = data.get("response") if isinstance(data.get("response"), dict) else None
    usage = None
    if response_obj is not None and isinstance(response_obj.get("usage"), dict):
        usage = response_obj["usage"]
    elif isinstance(data.get("usage"), dict):
        usage = data["usage"]
    if usage is None:
        return None

    prompt_tokens = _as_non_neg_int(usage.get("input_tokens"))
    completion_tokens = _as_non_neg_int(usage.get("output_tokens"))
    cached_tokens = _extract_cached_tokens_from_usage(usage)
    if prompt_tokens is None and cached_tokens is None and completion_tokens is None:
        return None

    return CacheTelemetry(
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        cache_creation_tokens=None,
        completion_tokens=completion_tokens,
        token_count_mode=TokenCountMode.BACKEND_REPORTED,
        raw_usage_json=canonical_json(usage),
    )


def _extract_from_anthropic_usage(usage: dict[str, Any]) -> CacheTelemetry | None:
    input_tokens = _as_non_neg_int(usage.get("input_tokens"))
    cache_read = _as_non_neg_int(usage.get("cache_read_input_tokens"))
    cache_create = _as_non_neg_int(usage.get("cache_creation_input_tokens"))
    output_tokens = _as_non_neg_int(usage.get("output_tokens"))
    cache_create_obj = usage.get("cache_creation")
    cache_create_5m: int | None = None
    cache_create_1h: int | None = None
    if isinstance(cache_create_obj, dict):
        cache_create_5m = _as_non_neg_int(cache_create_obj.get("ephemeral_5m_input_tokens"))
        cache_create_1h = _as_non_neg_int(cache_create_obj.get("ephemeral_1h_input_tokens"))
    if cache_create is None and (cache_create_5m is not None or cache_create_1h is not None):
        cache_create = (cache_create_5m or 0) + (cache_create_1h or 0)

    if (
        input_tokens is None
        and cache_read is None
        and cache_create is None
        and output_tokens is None
    ):
        return None

    prompt_tokens: int | None = None
    if input_tokens is not None or cache_read is not None or cache_create is not None:
        prompt_tokens = (input_tokens or 0) + (cache_read or 0) + (cache_create or 0)

    return CacheTelemetry(
        prompt_tokens=prompt_tokens,
        cached_tokens=cache_read,
        cache_creation_tokens=cache_create,
        completion_tokens=output_tokens,
        token_count_mode=TokenCountMode.BACKEND_REPORTED,
        raw_usage_json=canonical_json(usage),
        cache_creation_5m_tokens=cache_create_5m,
        cache_creation_1h_tokens=cache_create_1h,
    )


def _extract_from_ollama_obj(data: dict[str, Any]) -> CacheTelemetry | None:
    prompt_tokens = _as_non_neg_int(data.get("prompt_eval_count"))
    completion_tokens = _as_non_neg_int(data.get("eval_count"))
    cached_tokens = _as_non_neg_int(data.get("prompt_eval_cached_count"))
    load_duration_ms = _as_non_neg_ms_from_ns(data.get("load_duration"))
    prompt_eval_duration_ms = _as_non_neg_ms_from_ns(data.get("prompt_eval_duration"))
    raw_parts: dict[str, Any] = {}

    if prompt_tokens is not None:
        raw_parts["prompt_eval_count"] = prompt_tokens
    if cached_tokens is not None:
        raw_parts["prompt_eval_cached_count"] = cached_tokens
    if completion_tokens is not None:
        raw_parts["eval_count"] = completion_tokens
    if load_duration_ms is not None:
        raw_parts["load_duration"] = data.get("load_duration")
    if prompt_eval_duration_ms is not None:
        raw_parts["prompt_eval_duration"] = data.get("prompt_eval_duration")

    timings = data.get("timings") if isinstance(data.get("timings"), dict) else None
    if timings is not None:
        raw_parts["timings"] = timings
        cache_n = _as_non_neg_int(timings.get("cache_n"))
        prompt_n = _as_non_neg_int(timings.get("prompt_n"))
        predicted_n = _as_non_neg_int(timings.get("predicted_n"))
        if cached_tokens is None and cache_n is not None:
            cached_tokens = cache_n
        if prompt_tokens is None and (cache_n is not None or prompt_n is not None):
            prompt_tokens = (cache_n or 0) + (prompt_n or 0)
        if completion_tokens is None and predicted_n is not None:
            completion_tokens = predicted_n

    if (
        prompt_tokens is None
        and cached_tokens is None
        and completion_tokens is None
        and load_duration_ms is None
        and prompt_eval_duration_ms is None
    ):
        return None

    return CacheTelemetry(
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        cache_creation_tokens=None,
        completion_tokens=completion_tokens,
        token_count_mode=TokenCountMode.BACKEND_REPORTED,
        raw_usage_json=canonical_json(raw_parts),
        load_duration_ms=load_duration_ms,
        prompt_eval_duration_ms=prompt_eval_duration_ms,
    )


def _extract_from_gemini_obj(data: dict[str, Any]) -> CacheTelemetry | None:
    usage = data.get("usageMetadata")
    if not isinstance(usage, dict):
        return None
    prompt_tokens = _as_non_neg_int(usage.get("promptTokenCount"))
    cached_tokens = _as_non_neg_int(usage.get("cachedContentTokenCount"))
    candidates_tokens = _as_non_neg_int(usage.get("candidatesTokenCount"))
    thoughts_tokens = _as_non_neg_int(usage.get("thoughtsTokenCount"))
    completion_tokens: int | None = None
    if candidates_tokens is not None or thoughts_tokens is not None:
        completion_tokens = (candidates_tokens or 0) + (thoughts_tokens or 0)

    if prompt_tokens is None and cached_tokens is None and completion_tokens is None:
        return None
    return CacheTelemetry(
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        cache_creation_tokens=None,
        completion_tokens=completion_tokens,
        token_count_mode=TokenCountMode.BACKEND_REPORTED,
        raw_usage_json=canonical_json(usage),
    )


def extract_response_telemetry(body: bytes, provider: ProviderFormat) -> CacheTelemetry | None:
    """Extract backend-reported cache/token telemetry from a non-streaming JSON body."""
    if not body:
        return None
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    if provider is ProviderFormat.OPENAI_CHAT:
        return _extract_from_openai_chat_obj(data)
    if provider is ProviderFormat.OPENAI_RESPONSES:
        return _extract_from_openai_responses_obj(data)
    if provider is ProviderFormat.ANTHROPIC_MESSAGES:
        usage = data.get("usage")
        return _extract_from_anthropic_usage(usage) if isinstance(usage, dict) else None
    if provider is ProviderFormat.OLLAMA_CHAT:
        return _extract_from_ollama_obj(data)
    if provider is ProviderFormat.GEMINI_GENERATE:
        return _extract_from_gemini_obj(data)

    # UNKNOWN fallback: probe each known shape in order.
    if isinstance(data.get("usageMetadata"), dict):
        return _extract_from_gemini_obj(data)
    if isinstance(data.get("usage"), dict):
        usage = data["usage"]
        if any(k in usage for k in ("cache_read_input_tokens", "cache_creation_input_tokens")):
            return _extract_from_anthropic_usage(usage)
        if "input_tokens" in usage or "output_tokens" in usage:
            return _extract_from_openai_responses_obj(data)
    for extractor in (
        _extract_from_openai_chat_obj,
        _extract_from_ollama_obj,
        _extract_from_openai_responses_obj,
        _extract_from_gemini_obj,
    ):
        result = extractor(data)
        if result is not None:
            return result
    return None


_DEFAULT_MAX_SSE_BUFFER_BYTES = 1024 * 1024


class SSETelemetryAccumulator:
    """Incremental parser for SSE and NDJSON streams extracting TTFT signals and usage."""

    def __init__(
        self,
        provider: ProviderFormat,
        *,
        max_buffer_bytes: int = _DEFAULT_MAX_SSE_BUFFER_BYTES,
    ) -> None:
        self._provider = provider
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._buffer_bytes = 0
        self._max_buffer_bytes = max(1, max_buffer_bytes)
        self._discarding_oversized_line = False
        self._buffer_overflowed = False
        self._current_event: str | None = None

        self._has_metrics = False
        self._prompt_tokens: int | None = None
        self._cached_tokens: int | None = None
        self._cache_creation_tokens: int | None = None
        self._cache_creation_5m_tokens: int | None = None
        self._cache_creation_1h_tokens: int | None = None
        self._completion_tokens: int | None = None
        self._anthropic_input_tokens: int | None = None
        self._load_duration_ms: float | None = None
        self._prompt_eval_duration_ms: float | None = None
        self._raw_events: dict[str, Any] = {}

    @property
    def buffer_overflowed(self) -> bool:
        """Return True if an oversized line exceeded the buffer cap and was discarded."""
        return self._buffer_overflowed

    def feed(self, chunk: bytes) -> bool:
        """Feed a raw network chunk and return True if it contains generation content."""
        if not chunk:
            return False
        text = self._decoder.decode(chunk, final=False)
        found_content = False
        start = 0

        while True:
            nl = text.find("\n", start)
            if nl == -1:
                break
            seg = text[start:nl]
            start = nl + 1
            if self._discarding_oversized_line:
                self._discarding_oversized_line = False
                continue
            seg_bytes = len(seg.encode("utf-8"))
            if self._buffer_bytes + seg_bytes > self._max_buffer_bytes:
                self._buffer = ""
                self._buffer_bytes = 0
                self._buffer_overflowed = True
                continue
            line = self._buffer + seg
            self._buffer = ""
            self._buffer_bytes = 0
            if line.endswith("\r"):
                line = line[:-1]
            if self._process_line(line):
                found_content = True

        tail = text[start:]
        if tail and not self._discarding_oversized_line:
            tail_bytes = len(tail.encode("utf-8"))
            if self._buffer_bytes + tail_bytes > self._max_buffer_bytes:
                self._buffer = ""
                self._buffer_bytes = 0
                self._discarding_oversized_line = True
                self._buffer_overflowed = True
            else:
                self._buffer += tail
                self._buffer_bytes += tail_bytes
        return found_content

    def finalize(self) -> CacheTelemetry | None:
        """Flush any buffered tail and return consolidated backend telemetry."""
        tail = self._decoder.decode(b"", final=True)
        if self._discarding_oversized_line:
            self._buffer = ""
            self._buffer_bytes = 0
            self._discarding_oversized_line = False
        elif tail:
            tail_bytes = len(tail.encode("utf-8"))
            if self._buffer_bytes + tail_bytes > self._max_buffer_bytes:
                self._buffer = ""
                self._buffer_bytes = 0
                self._buffer_overflowed = True
            else:
                self._buffer += tail
                self._buffer_bytes += tail_bytes
        if self._buffer:
            line = self._buffer.rstrip("\r")
            self._buffer = ""
            self._buffer_bytes = 0
            self._process_line(line)

        if not self._has_metrics:
            return None

        prompt_tokens = self._prompt_tokens
        if self._provider is ProviderFormat.ANTHROPIC_MESSAGES and (
            self._anthropic_input_tokens is not None
            or self._cached_tokens is not None
            or self._cache_creation_tokens is not None
        ):
            prompt_tokens = (
                (self._anthropic_input_tokens or 0)
                + (self._cached_tokens or 0)
                + (self._cache_creation_tokens or 0)
            )

        return CacheTelemetry(
            prompt_tokens=prompt_tokens,
            cached_tokens=self._cached_tokens,
            cache_creation_tokens=self._cache_creation_tokens,
            completion_tokens=self._completion_tokens,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
            raw_usage_json=canonical_json(self._raw_events) if self._raw_events else None,
            load_duration_ms=self._load_duration_ms,
            prompt_eval_duration_ms=self._prompt_eval_duration_ms,
            cache_creation_5m_tokens=self._cache_creation_5m_tokens,
            cache_creation_1h_tokens=self._cache_creation_1h_tokens,
        )

    def _process_line(self, line: str) -> bool:
        stripped = line.strip()
        if not stripped:
            self._current_event = None
            return False
        if stripped.startswith(":"):
            return False
        if stripped.startswith("event:"):
            self._current_event = stripped[6:].strip() or None
            return False

        payload_str: str | None = None
        if stripped.startswith("data:"):
            candidate = stripped[5:].strip()
            if not candidate or candidate == "[DONE]":
                return False
            payload_str = candidate
        elif stripped.startswith("{"):
            payload_str = stripped
        else:
            return False

        try:
            obj = json.loads(payload_str)
        except json.JSONDecodeError:
            return False
        if not isinstance(obj, dict):
            return False

        event_name = self._current_event
        self._merge_telemetry(event_name, obj)
        return self._has_useful_content(event_name, obj)

    def _has_useful_content(self, event_name: str | None, obj: dict[str, Any]) -> bool:
        obj_type = obj.get("type") if isinstance(obj.get("type"), str) else None
        effective_event = obj_type or event_name

        if self._provider is ProviderFormat.ANTHROPIC_MESSAGES or (
            self._provider is ProviderFormat.UNKNOWN and effective_event == "content_block_delta"
        ):
            if effective_event != "content_block_delta":
                return False
            delta = obj.get("delta")
            if not isinstance(delta, dict):
                return False
            return bool(delta.get("text") or delta.get("partial_json") or delta.get("thinking"))

        if self._provider is ProviderFormat.OPENAI_RESPONSES or (
            self._provider is ProviderFormat.UNKNOWN
            and effective_event in _RESPONSES_CONTENT_EVENTS
        ):
            if effective_event not in _RESPONSES_CONTENT_EVENTS:
                return False
            delta_val = obj.get("delta")
            return bool(delta_val) if delta_val is not None else True

        if self._provider is ProviderFormat.OLLAMA_CHAT:
            message = obj.get("message")
            if isinstance(message, dict) and (message.get("content") or message.get("tool_calls")):
                return True
            return bool(obj.get("response"))

        if self._provider is ProviderFormat.GEMINI_GENERATE or (
            self._provider is ProviderFormat.UNKNOWN and isinstance(obj.get("candidates"), list)
        ):
            candidates = obj.get("candidates")
            if isinstance(candidates, list):
                for cand in candidates:
                    if not isinstance(cand, dict):
                        continue
                    content = cand.get("content")
                    parts = content.get("parts") if isinstance(content, dict) else None
                    if isinstance(parts, list):
                        for part in parts:
                            if isinstance(part, dict) and (
                                part.get("text") or part.get("functionCall")
                            ):
                                return True
            return False

        # OpenAI Chat (and UNKNOWN fallback).
        choices = obj.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    continue
                if (
                    delta.get("content")
                    or delta.get("tool_calls")
                    or delta.get("reasoning_content")
                    or delta.get("reasoning")
                ):
                    return True
        if self._provider is ProviderFormat.UNKNOWN:
            message = obj.get("message")
            if isinstance(message, dict) and (message.get("content") or message.get("tool_calls")):
                return True
        return False

    def _merge_anthropic_usage(self, key: str, usage: dict[str, Any]) -> None:
        inp = _as_non_neg_int(usage.get("input_tokens"))
        read = _as_non_neg_int(usage.get("cache_read_input_tokens"))
        create = _as_non_neg_int(usage.get("cache_creation_input_tokens"))
        out = _as_non_neg_int(usage.get("output_tokens"))
        cache_create_obj = usage.get("cache_creation")
        c5m: int | None = None
        c1h: int | None = None
        if isinstance(cache_create_obj, dict):
            c5m = _as_non_neg_int(cache_create_obj.get("ephemeral_5m_input_tokens"))
            c1h = _as_non_neg_int(cache_create_obj.get("ephemeral_1h_input_tokens"))
        if create is None and (c5m is not None or c1h is not None):
            create = (c5m or 0) + (c1h or 0)
        if inp is None and read is None and create is None and out is None:
            return
        self._has_metrics = True
        self._raw_events[key] = usage
        if inp is not None:
            self._anthropic_input_tokens = inp
        if read is not None:
            self._cached_tokens = read
        if create is not None:
            self._cache_creation_tokens = create
        if c5m is not None:
            self._cache_creation_5m_tokens = c5m
        if c1h is not None:
            self._cache_creation_1h_tokens = c1h
        if out is not None:
            self._completion_tokens = out

    def _apply_extracted(self, key: str, extracted: CacheTelemetry | None) -> None:
        if extracted is None:
            return
        self._has_metrics = True
        if extracted.prompt_tokens is not None:
            self._prompt_tokens = extracted.prompt_tokens
        if extracted.cached_tokens is not None:
            self._cached_tokens = extracted.cached_tokens
        if extracted.cache_creation_tokens is not None:
            self._cache_creation_tokens = extracted.cache_creation_tokens
        if extracted.completion_tokens is not None:
            self._completion_tokens = extracted.completion_tokens
        if extracted.load_duration_ms is not None:
            self._load_duration_ms = extracted.load_duration_ms
        if extracted.prompt_eval_duration_ms is not None:
            self._prompt_eval_duration_ms = extracted.prompt_eval_duration_ms
        if extracted.raw_usage_json is not None:
            self._raw_events[key] = json.loads(extracted.raw_usage_json)

    def _merge_telemetry(self, event_name: str | None, obj: dict[str, Any]) -> None:
        obj_type = obj.get("type") if isinstance(obj.get("type"), str) else None
        effective_event = obj_type or event_name

        if self._provider is ProviderFormat.ANTHROPIC_MESSAGES:
            if effective_event == "message_start":
                msg = obj.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                    self._merge_anthropic_usage("message_start", msg["usage"])
            elif effective_event == "message_delta":
                if isinstance(obj.get("usage"), dict):
                    self._merge_anthropic_usage("message_delta", obj["usage"])
            elif isinstance(obj.get("usage"), dict):
                self._merge_anthropic_usage(effective_event or "usage", obj["usage"])
            return

        if self._provider is ProviderFormat.OPENAI_RESPONSES:
            extracted = _extract_from_openai_responses_obj(obj)
            self._apply_extracted(effective_event or "usage", extracted)
            return

        if self._provider is ProviderFormat.OLLAMA_CHAT:
            extracted = _extract_from_ollama_obj(obj)
            self._apply_extracted("ollama", extracted)
            return

        if self._provider is ProviderFormat.OPENAI_CHAT:
            extracted = _extract_from_openai_chat_obj(obj)
            self._apply_extracted("openai_chat", extracted)
            return

        if self._provider is ProviderFormat.GEMINI_GENERATE:
            extracted = _extract_from_gemini_obj(obj)
            self._apply_extracted("gemini", extracted)
            return

        # UNKNOWN fallback
        if isinstance(obj.get("usageMetadata"), dict):
            extracted = _extract_from_gemini_obj(obj)
            self._apply_extracted("gemini", extracted)
            return
        if effective_event == "message_start":
            msg = obj.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                self._merge_anthropic_usage("message_start", msg["usage"])
                return
        if effective_event == "message_delta" and isinstance(obj.get("usage"), dict):
            self._merge_anthropic_usage("message_delta", obj["usage"])
            return
        for key, extractor in (
            ("openai_chat", _extract_from_openai_chat_obj),
            ("responses", _extract_from_openai_responses_obj),
            ("ollama", _extract_from_ollama_obj),
        ):
            extracted = extractor(obj)
            if extracted is not None:
                self._apply_extracted(key, extracted)
                return


__all__ = [
    "SSETelemetryAccumulator",
    "build_raw_prefix_bytes",
    "detect_provider",
    "extract_response_telemetry",
    "parse_request_payload",
]
