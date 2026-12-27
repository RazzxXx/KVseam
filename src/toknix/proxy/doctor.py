"""Two-turn micro-probe verifying live backend KV-cache telemetry and reuse."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx

from toknix.models import CacheTelemetry, ProviderFormat, extract_response_telemetry


@dataclass(frozen=True, slots=True)
class DoctorProbeResult:
    """Structured result of a ``toknix doctor`` two-turn cache probe."""

    upstream_url: str
    provider: ProviderFormat
    model: str
    endpoint: str
    prefix_tokens_requested: int
    reachable: bool
    turn1_status: int | None
    turn2_status: int | None
    turn1_ttft_ms: float | None
    turn2_ttft_ms: float | None
    ttft_drop_pct: float | None
    turn1_telemetry: CacheTelemetry | None
    turn2_telemetry: CacheTelemetry | None
    cache_telemetry_present: bool
    cache_hit_observed: bool
    diagnostics: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "upstream_url": self.upstream_url,
            "provider": self.provider.value,
            "model": self.model,
            "endpoint": self.endpoint,
            "prefix_tokens_requested": self.prefix_tokens_requested,
            "reachable": self.reachable,
            "turn1_status": self.turn1_status,
            "turn2_status": self.turn2_status,
            "turn1_ttft_ms": self.turn1_ttft_ms,
            "turn2_ttft_ms": self.turn2_ttft_ms,
            "ttft_drop_pct": self.ttft_drop_pct,
            "turn1_telemetry": (
                None if self.turn1_telemetry is None else self.turn1_telemetry.to_dict()
            ),
            "turn2_telemetry": (
                None if self.turn2_telemetry is None else self.turn2_telemetry.to_dict()
            ),
            "cache_telemetry_present": self.cache_telemetry_present,
            "cache_hit_observed": self.cache_hit_observed,
            "diagnostics": list(self.diagnostics),
        }


def _resolve_provider(upstream_url: str, provider: str) -> ProviderFormat:
    normalized = provider.strip().lower()
    if normalized == "ollama":
        return ProviderFormat.OLLAMA_CHAT
    if normalized == "anthropic":
        return ProviderFormat.ANTHROPIC_MESSAGES
    if normalized == "gemini":
        return ProviderFormat.GEMINI_GENERATE
    if normalized == "openai":
        return ProviderFormat.OPENAI_CHAT
    low = upstream_url.lower()
    if ":11434" in low or "ollama" in low or low.endswith("/api/chat"):
        return ProviderFormat.OLLAMA_CHAT
    if "anthropic" in low or low.endswith("/messages"):
        return ProviderFormat.ANTHROPIC_MESSAGES
    if "googleapis.com" in low or "generativelanguage" in low or ":generatecontent" in low:
        return ProviderFormat.GEMINI_GENERATE
    return ProviderFormat.OPENAI_CHAT


def _build_url(upstream_url: str, endpoint: str) -> str:
    base = upstream_url.rstrip("/")
    req_path = endpoint if endpoint.startswith("/") else f"/{endpoint}"
    if base.lower().endswith("/v1") and req_path.startswith("/v1/"):
        req_path = req_path[3:]
    return f"{base}{req_path}"


def _build_probe_payload(
    provider: ProviderFormat,
    model: str,
    prefix_text: str,
    user_suffix: str,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    headers = {"content-type": "application/json"}
    if provider is ProviderFormat.OLLAMA_CHAT:
        return (
            "/api/chat",
            headers,
            {
                "model": model,
                "stream": False,
                "messages": [
                    {"role": "system", "content": prefix_text},
                    {"role": "user", "content": user_suffix},
                ],
                "options": {"num_predict": 4, "temperature": 0},
            },
        )
    if provider is ProviderFormat.ANTHROPIC_MESSAGES:
        headers["anthropic-version"] = "2023-06-01"
        return (
            "/v1/messages",
            headers,
            {
                "model": model,
                "max_tokens": 16,
                "stream": False,
                "system": [
                    {
                        "type": "text",
                        "text": prefix_text,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                "messages": [{"role": "user", "content": user_suffix}],
            },
        )
    if provider is ProviderFormat.GEMINI_GENERATE:
        return (
            f"/v1beta/models/{model}:generateContent",
            headers,
            {
                "systemInstruction": {"parts": [{"text": prefix_text}]},
                "contents": [{"role": "user", "parts": [{"text": user_suffix}]}],
                "generationConfig": {"maxOutputTokens": 16, "temperature": 0},
            },
        )
    return (
        "/v1/chat/completions",
        headers,
        {
            "model": model,
            "max_tokens": 16,
            "stream": False,
            "messages": [
                {"role": "system", "content": prefix_text},
                {"role": "user", "content": user_suffix},
            ],
        },
    )


async def arun_doctor_probe(
    upstream_url: str,
    *,
    model: str | None = None,
    provider: str = "auto",
    prefix_tokens: int = 160,
    timeout_seconds: float = 60.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> DoctorProbeResult:
    """Send two consecutive requests with an identical prefix to inspect live cache behavior."""
    resolved = _resolve_provider(upstream_url, provider)
    effective_model = model or (
        "llama3.1:8b"
        if resolved is ProviderFormat.OLLAMA_CHAT
        else (
            "claude-3-5-sonnet-20241022"
            if resolved is ProviderFormat.ANTHROPIC_MESSAGES
            else (
                "gemini-2.5-flash" if resolved is ProviderFormat.GEMINI_GENERATE else "gpt-4o-mini"
            )
        )
    )
    prefix_text = " ".join(f"toknix_probe_{i}" for i in range(max(16, prefix_tokens)))
    endpoint, headers, body1 = _build_probe_payload(
        resolved, effective_model, prefix_text, "Reply OK (probe 1)."
    )
    _, _, body2 = _build_probe_payload(
        resolved, effective_model, prefix_text, "Reply OK (probe 2)."
    )
    target_url = _build_url(upstream_url, endpoint)
    diagnostics: list[str] = []

    async with httpx.AsyncClient(timeout=timeout_seconds, transport=transport) as client:
        try:
            t1_start = time.perf_counter()
            r1 = await client.post(target_url, headers=headers, json=body1)
            t1_ms = (time.perf_counter() - t1_start) * 1000.0
            t2_start = time.perf_counter()
            r2 = await client.post(target_url, headers=headers, json=body2)
            t2_ms = (time.perf_counter() - t2_start) * 1000.0
        except httpx.RequestError as exc:
            return DoctorProbeResult(
                upstream_url=upstream_url,
                provider=resolved,
                model=effective_model,
                endpoint=endpoint,
                prefix_tokens_requested=prefix_tokens,
                reachable=False,
                turn1_status=None,
                turn2_status=None,
                turn1_ttft_ms=None,
                turn2_ttft_ms=None,
                ttft_drop_pct=None,
                turn1_telemetry=None,
                turn2_telemetry=None,
                cache_telemetry_present=False,
                cache_hit_observed=False,
                diagnostics=(f"Cannot reach upstream {target_url}: {exc}",),
            )

    tel1 = extract_response_telemetry(r1.content, resolved)
    tel2 = extract_response_telemetry(r2.content, resolved)
    cache_present = (tel2 is not None and tel2.cached_tokens is not None) or (
        tel1 is not None and tel1.cached_tokens is not None
    )
    cache_hit = bool(tel2 is not None and tel2.cached_tokens is not None and tel2.cached_tokens > 0)
    drop_pct = ((t1_ms - t2_ms) / t1_ms * 100.0) if t1_ms > 0 else None

    if r1.status_code >= 400 or r2.status_code >= 400:
        diagnostics.append(
            f"Upstream returned HTTP {r1.status_code}/{r2.status_code}; verify --model and API key."
        )

    if not cache_present:
        if resolved is ProviderFormat.OPENAI_CHAT:
            diagnostics.append(
                "Backend omitted cached token telemetry. On vLLM, start the server with "
                "--enable-prompt-tokens-details; on llama-server, send cache_prompt=true and "
                "ensure timings are enabled; on OpenAI, keep prompt_cache_key stable."
            )
        elif resolved is ProviderFormat.OLLAMA_CHAT:
            diagnostics.append(
                "Ollama response did not include prompt_eval_cached_count or timings.cache_n. "
                "Upgrade Ollama or use timings-capable endpoints to observe exact cache hits."
            )
        elif resolved is ProviderFormat.GEMINI_GENERATE:
            diagnostics.append(
                "Gemini response omitted usageMetadata.cachedContentTokenCount. Verify implicit "
                "caching threshold or pass an explicit cachedContent resource."
            )
        else:
            diagnostics.append(
                "Response omitted cache_read_input_tokens telemetry; verify prompt caching headers."
            )
    elif cache_hit:
        assert tel2 is not None and tel2.cached_tokens is not None
        diagnostics.append(
            f"Cache hit observed on turn 2: cached_tokens={tel2.cached_tokens} "
            f"(prompt_tokens={tel2.prompt_tokens})."
        )
    else:
        if resolved is ProviderFormat.ANTHROPIC_MESSAGES and prefix_tokens < 1024:
            diagnostics.append(
                "No cache hit observed; Anthropic prompt caching requires >= 1024 prefix tokens "
                "on cache_control blocks (re-run with --prefix-tokens 1100)."
            )
        elif resolved is ProviderFormat.OPENAI_CHAT and prefix_tokens < 1024:
            diagnostics.append(
                "No cache hit observed; OpenAI automatic prefix caching activates at >= 1024 "
                "prompt tokens (pass a stable prompt_cache_key; local llama.cpp/vLLM require "
                "cache_prompt=true and cache shorter prefixes)."
            )
        elif resolved is ProviderFormat.GEMINI_GENERATE and prefix_tokens < 1024:
            diagnostics.append(
                "No cache hit observed; Gemini implicit/explicit context caching typically "
                "requires >= 1024-2048 tokens (re-run with --prefix-tokens 2100)."
            )
        else:
            diagnostics.append(
                "Cache telemetry is present, but turn 2 reported cached_tokens=0. "
                "Check server prefix-caching flags (e.g. cache_prompt=true on llama.cpp), "
                "prompt_cache_key stability, and KV-cache capacity."
            )

    if (
        resolved is ProviderFormat.OLLAMA_CHAT
        and tel2 is not None
        and tel2.load_duration_ms is not None
        and tel2.load_duration_ms >= 500.0
    ):
        diagnostics.append(
            f"High Ollama load_duration ({tel2.load_duration_ms:.0f}ms) on turn 2: increase "
            "keep_alive (e.g. '30m' or -1) to keep the model loaded in memory."
        )

    return DoctorProbeResult(
        upstream_url=upstream_url,
        provider=resolved,
        model=effective_model,
        endpoint=endpoint,
        prefix_tokens_requested=prefix_tokens,
        reachable=True,
        turn1_status=r1.status_code,
        turn2_status=r2.status_code,
        turn1_ttft_ms=t1_ms,
        turn2_ttft_ms=t2_ms,
        ttft_drop_pct=drop_pct,
        turn1_telemetry=tel1,
        turn2_telemetry=tel2,
        cache_telemetry_present=cache_present,
        cache_hit_observed=cache_hit,
        diagnostics=tuple(diagnostics),
    )


def run_doctor_probe(
    upstream_url: str,
    *,
    model: str | None = None,
    provider: str = "auto",
    prefix_tokens: int = 160,
    timeout_seconds: float = 60.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> DoctorProbeResult:
    """Synchronous wrapper around :func:`arun_doctor_probe`."""
    return asyncio.run(
        arun_doctor_probe(
            upstream_url,
            model=model,
            provider=provider,
            prefix_tokens=prefix_tokens,
            timeout_seconds=timeout_seconds,
            transport=transport,
        )
    )


__all__ = ["DoctorProbeResult", "arun_doctor_probe", "run_doctor_probe"]
