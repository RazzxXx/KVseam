"""Transparent, dated reference pricing table for cloud LLM cache simulation."""

from __future__ import annotations

from dataclasses import dataclass

from kvseam.models import CacheTelemetry, ProviderFormat

PRICING_AS_OF = "2026-12"


@dataclass(frozen=True, slots=True)
class ModelPricing:
    """Per-model input pricing and cache multipliers (USD per 1M input tokens)."""

    model_family: str
    input_per_mtok_usd: float
    cache_read_multiplier: float
    cache_write_5m_multiplier: float
    cache_write_1h_multiplier: float
    pricing_as_of: str = PRICING_AS_OF
    is_override: bool = False


_REFERENCE_PRICING: tuple[tuple[str, float, float, float, float], ...] = (
    # (prefix, input_usd_per_mtok, read_mult, write_5m_mult, write_1h_mult)
    ("claude-opus-4", 15.0, 0.10, 1.25, 2.00),
    ("claude-sonnet-4", 3.0, 0.10, 1.25, 2.00),
    ("claude-3-7-sonnet", 3.0, 0.10, 1.25, 2.00),
    ("claude-3-5-sonnet", 3.0, 0.10, 1.25, 2.00),
    ("claude-3-5-haiku", 0.8, 0.10, 1.25, 2.00),
    ("claude-haiku-4", 1.0, 0.10, 1.25, 2.00),
    ("claude-", 3.0, 0.10, 1.25, 2.00),
    ("gpt-4o-mini", 0.15, 0.50, 1.00, 1.00),
    ("gpt-4o", 2.50, 0.50, 1.00, 1.00),
    ("gpt-4.1-mini", 0.40, 0.25, 1.00, 1.00),
    ("gpt-4.1", 2.00, 0.25, 1.00, 1.00),
    ("gpt-5", 1.25, 0.10, 1.00, 1.00),
    ("o3-mini", 1.10, 0.50, 1.00, 1.00),
    ("o3", 2.00, 0.25, 1.00, 1.00),
    ("o4-mini", 1.10, 0.25, 1.00, 1.00),
    ("gemini-2.5-pro", 1.25, 0.25, 1.00, 1.00),
    ("gemini-2.5-flash", 0.30, 0.25, 1.00, 1.00),
    ("gemini-2.0-flash", 0.10, 0.25, 1.00, 1.00),
    ("gemini-", 0.30, 0.25, 1.00, 1.00),
)


def _default_multipliers_for_provider(provider: ProviderFormat) -> tuple[float, float, float]:
    if provider is ProviderFormat.ANTHROPIC_MESSAGES:
        return (0.10, 1.25, 2.00)
    if provider is ProviderFormat.GEMINI_GENERATE:
        return (0.25, 1.00, 1.00)
    return (0.50, 1.00, 1.00)


def resolve_pricing(
    model: str | None,
    provider: ProviderFormat,
    *,
    input_price_per_mtok: float | None = None,
) -> ModelPricing | None:
    """Resolve dated USD pricing for *model*, returning ``None`` for local/unpriced models."""
    if input_price_per_mtok is not None:
        if input_price_per_mtok < 0:
            raise ValueError("input_price_per_mtok must be non-negative")
        read_m, w5_m, w1h_m = _default_multipliers_for_provider(provider)
        norm_model = (model or provider.value).strip()
        return ModelPricing(
            model_family=norm_model,
            input_per_mtok_usd=input_price_per_mtok,
            cache_read_multiplier=read_m,
            cache_write_5m_multiplier=w5_m,
            cache_write_1h_multiplier=w1h_m,
            pricing_as_of=PRICING_AS_OF,
            is_override=True,
        )

    # Never invent cloud API USD costs for local runtimes.
    if provider is ProviderFormat.OLLAMA_CHAT:
        return None
    if not model:
        return None

    low = model.strip().lower()
    for prefix, inp, read_m, w5_m, w1h_m in _REFERENCE_PRICING:
        if low.startswith(prefix):
            return ModelPricing(
                model_family=prefix.rstrip("-"),
                input_per_mtok_usd=inp,
                cache_read_multiplier=read_m,
                cache_write_5m_multiplier=w5_m,
                cache_write_1h_multiplier=w1h_m,
                pricing_as_of=PRICING_AS_OF,
                is_override=False,
            )
    return None


def calculate_turn_input_cost_usd(
    telemetry: CacheTelemetry,
    pricing: ModelPricing,
    *,
    fallback_prompt_tokens: int = 0,
) -> float:
    """Estimate USD input+cache cost for one turn using 5-token Anthropic semantics."""
    unit = pricing.input_per_mtok_usd / 1_000_000.0
    read_toks = max(0, telemetry.cached_tokens or 0)
    c5m = telemetry.cache_creation_5m_tokens
    c1h = telemetry.cache_creation_1h_tokens
    if c5m is not None or c1h is not None:
        w5m = max(0, c5m or 0)
        w1h = max(0, c1h or 0)
        total_create = max(telemetry.cache_creation_tokens or 0, w5m + w1h)
        unsplit_create = max(0, total_create - (w5m + w1h))
        write_cost = (
            (w5m + unsplit_create) * unit * pricing.cache_write_5m_multiplier
            + w1h * unit * pricing.cache_write_1h_multiplier
        )
        all_create = w5m + w1h + unsplit_create
    else:
        all_create = max(0, telemetry.cache_creation_tokens or 0)
        write_cost = all_create * unit * pricing.cache_write_5m_multiplier

    prompt_toks = (
        telemetry.prompt_tokens if telemetry.prompt_tokens is not None else fallback_prompt_tokens
    )
    uncached = max(0, prompt_toks - read_toks - all_create)
    read_cost = read_toks * unit * pricing.cache_read_multiplier
    return uncached * unit + read_cost + write_cost


__all__ = [
    "ModelPricing",
    "PRICING_AS_OF",
    "calculate_turn_input_cost_usd",
    "resolve_pricing",
]
