"""Offline What-If simulator quantifying token, block, USD, and TTL (5m vs 1h) savings."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from kvseam.analyzer.diagnostics import SessionAnalysis, analyze_session, strip_volatile_patterns
from kvseam.analyzer.pricing import ModelPricing, calculate_turn_input_cost_usd, resolve_pricing
from kvseam.models import (
    CapturedTurn,
    RootCauseCode,
    SystemBlock,
    ToolSpec,
    build_raw_prefix_bytes,
    count_tokens,
    sha256_hex,
)


@dataclass(frozen=True, slots=True)
class FixImpact:
    """Measured offline impact of a single deterministic transformation."""

    fix_id: str
    description: str
    simulated_prefix_reuse_rate: float | None
    simulated_wasted_tokens: int
    tokens_rescued: int
    blocks_rescued: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fix_id": self.fix_id,
            "description": self.description,
            "simulated_prefix_reuse_rate": self.simulated_prefix_reuse_rate,
            "simulated_wasted_tokens": self.simulated_wasted_tokens,
            "tokens_rescued": self.tokens_rescued,
            "blocks_rescued": self.blocks_rescued,
        }


@dataclass(frozen=True, slots=True)
class TTLSimulation:
    """Economic comparison of 5-minute vs 1-hour cache TTL across session idle gaps."""

    pauses_between_5m_and_1h: int
    pauses_over_1h: int
    rewrites_5m: int
    rewrites_1h: int
    est_cost_5m_usd: float | None
    est_cost_1h_usd: float | None
    est_savings_1h_usd: float | None
    recommendation: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pauses_between_5m_and_1h": self.pauses_between_5m_and_1h,
            "pauses_over_1h": self.pauses_over_1h,
            "rewrites_5m": self.rewrites_5m,
            "rewrites_1h": self.rewrites_1h,
            "est_cost_5m_usd": self.est_cost_5m_usd,
            "est_cost_1h_usd": self.est_cost_1h_usd,
            "est_savings_1h_usd": self.est_savings_1h_usd,
            "recommendation": self.recommendation,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class SimulationReport:
    """Before-vs-after offline What-If simulation report."""

    session_id: str
    block_size: int
    baseline_prefix_reuse_rate: float | None
    simulated_prefix_reuse_rate: float | None
    baseline_wasted_tokens: int
    simulated_wasted_tokens: int
    baseline_invalidated_blocks: int
    simulated_invalidated_blocks: int
    tokens_rescued: int
    blocks_rescued: int
    is_estimated: bool
    fix_impacts: tuple[FixImpact, ...]
    pricing_model: str | None = None
    pricing_as_of: str | None = None
    input_price_per_mtok_usd: float | None = None
    est_actual_cost_usd: float | None = None
    est_wasted_cost_usd: float | None = None
    est_simulated_cost_usd: float | None = None
    est_savings_usd: float | None = None
    ttl_simulation: TTLSimulation | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "block_size": self.block_size,
            "baseline_prefix_reuse_rate": self.baseline_prefix_reuse_rate,
            "simulated_prefix_reuse_rate": self.simulated_prefix_reuse_rate,
            "baseline_wasted_tokens": self.baseline_wasted_tokens,
            "simulated_wasted_tokens": self.simulated_wasted_tokens,
            "baseline_invalidated_blocks": self.baseline_invalidated_blocks,
            "simulated_invalidated_blocks": self.simulated_invalidated_blocks,
            "tokens_rescued": self.tokens_rescued,
            "blocks_rescued": self.blocks_rescued,
            "is_estimated": self.is_estimated,
            "fix_impacts": [impact.to_dict() for impact in self.fix_impacts],
            "pricing_model": self.pricing_model,
            "pricing_as_of": self.pricing_as_of,
            "input_price_per_mtok_usd": self.input_price_per_mtok_usd,
            "est_actual_cost_usd": self.est_actual_cost_usd,
            "est_wasted_cost_usd": self.est_wasted_cost_usd,
            "est_simulated_cost_usd": self.est_simulated_cost_usd,
            "est_savings_usd": self.est_savings_usd,
            "ttl_simulation": (
                None if self.ttl_simulation is None else self.ttl_simulation.to_dict()
            ),
        }


def _parse_ts(raw: str) -> float | None:
    if not raw:
        return None
    norm = raw.strip()
    if norm.endswith("Z"):
        norm = f"{norm[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _turn_prompt_tokens(turn: CapturedTurn) -> int:
    if turn.telemetry.prompt_tokens is not None and turn.telemetry.prompt_tokens > 0:
        return turn.telemetry.prompt_tokens
    norm = turn.normalized_payload
    if norm is not None:
        text = norm.raw_prefix_bytes.decode("utf-8", errors="replace")
        return count_tokens(text, model=turn.model or None).count
    return 0


def _simulate_ttl_5m_vs_1h(
    ordered: Sequence[CapturedTurn],
    pricing: ModelPricing | None,
) -> TTLSimulation:
    pauses_5m_1h = 0
    pauses_over_1h = 0
    rewrites_5m = 0
    rewrites_1h = 0
    cost_5m = 0.0
    cost_1h = 0.0

    for idx, turn in enumerate(ordered):
        prefix_toks = _turn_prompt_tokens(turn)
        if idx == 0:
            if pricing is not None:
                unit = pricing.input_per_mtok_usd / 1_000_000.0
                cost_5m += prefix_toks * unit * pricing.cache_write_5m_multiplier
                cost_1h += prefix_toks * unit * pricing.cache_write_1h_multiplier
            continue

        prev_ts = _parse_ts(ordered[idx - 1].timestamp_utc)
        curr_ts = _parse_ts(turn.timestamp_utc)
        gap = (curr_ts - prev_ts) if (prev_ts is not None and curr_ts is not None) else 0.0
        reusable = min(_turn_prompt_tokens(ordered[idx - 1]), prefix_toks)
        unit = (pricing.input_per_mtok_usd / 1_000_000.0) if pricing is not None else 0.0

        if gap > 3600.0:
            pauses_over_1h += 1
            rewrites_5m += 1
            rewrites_1h += 1
            cost_5m += reusable * unit * (pricing.cache_write_5m_multiplier if pricing else 0.0)
            cost_1h += reusable * unit * (pricing.cache_write_1h_multiplier if pricing else 0.0)
        elif gap > 300.0:
            pauses_5m_1h += 1
            rewrites_5m += 1
            cost_5m += reusable * unit * (pricing.cache_write_5m_multiplier if pricing else 0.0)
            cost_1h += reusable * unit * (pricing.cache_read_multiplier if pricing else 0.0)
        else:
            cost_5m += reusable * unit * (pricing.cache_read_multiplier if pricing else 0.0)
            cost_1h += reusable * unit * (pricing.cache_read_multiplier if pricing else 0.0)

    if pricing is None:
        return TTLSimulation(
            pauses_between_5m_and_1h=pauses_5m_1h,
            pauses_over_1h=pauses_over_1h,
            rewrites_5m=rewrites_5m,
            rewrites_1h=rewrites_1h,
            est_cost_5m_usd=None,
            est_cost_1h_usd=None,
            est_savings_1h_usd=None,
            recommendation="not_applicable_local",
            reason="Local inference ($0 API cost — pass --input-price to model cloud TTL cost).",
        )

    savings = cost_5m - cost_1h
    if savings > 0:
        return TTLSimulation(
            pauses_between_5m_and_1h=pauses_5m_1h,
            pauses_over_1h=pauses_over_1h,
            rewrites_5m=rewrites_5m,
            rewrites_1h=rewrites_1h,
            est_cost_5m_usd=round(cost_5m, 6),
            est_cost_1h_usd=round(cost_1h, 6),
            est_savings_1h_usd=round(savings, 6),
            recommendation="upgrade_1h",
            reason=(
                f"{pauses_5m_1h} idle gap(s) between 5m and 1h triggered {rewrites_5m} rewrite(s) "
                f"at 5m TTL; 1h TTL saves est. ${savings:.4f}."
            ),
        )
    return TTLSimulation(
        pauses_between_5m_and_1h=pauses_5m_1h,
        pauses_over_1h=pauses_over_1h,
        rewrites_5m=rewrites_5m,
        rewrites_1h=rewrites_1h,
        est_cost_5m_usd=round(cost_5m, 6),
        est_cost_1h_usd=round(cost_1h, 6),
        est_savings_1h_usd=round(savings, 6),
        recommendation="stay_5m",
        reason="5m TTL is cheaper or equal given the observed idle pauses in this session.",
    )


_PAYLOAD_INDEPENDENT_EVICTIONS = frozenset(
    {
        RootCauseCode.CACHE_TTL_EXPIRED,
        RootCauseCode.INTERLEAVED_REQUEST_EVICTION,
        RootCauseCode.MODEL_SWITCH,
        RootCauseCode.PARALLEL_COLD_RACE,
        RootCauseCode.MODEL_UNLOADED_EVICTION,
        RootCauseCode.RUNNER_OPTIONS_DRIFT,
    }
)


def _sanitize_counterfactual_telemetry(
    original_turns: Sequence[CapturedTurn],
    transformed_turns: Sequence[CapturedTurn],
    baseline: SessionAnalysis,
) -> list[CapturedTurn]:
    """Clear stale cache telemetry on counterfactual turns affected by payload repairs.

    Preserves telemetry untouched for turns whose baseline root cause is a
    payload-independent eviction so the simulator never invents impossible hits.
    Never mutates the input turn or telemetry objects.
    """
    repaired_seqs: set[int] = set()
    for orig, new in zip(original_turns, transformed_turns, strict=True):
        orig_norm = orig.normalized_payload
        new_norm = new.normalized_payload
        if orig_norm is None or new_norm is None:
            continue
        if (
            orig_norm.prefix_hash != new_norm.prefix_hash
            or orig_norm.raw_prefix_bytes != new_norm.raw_prefix_bytes
        ):
            repaired_seqs.add(orig.seq_num)

    if not repaired_seqs:
        return list(transformed_turns)

    reports_by_seq = {rep.seq_num: rep for rep in baseline.turn_reports}
    sanitized: list[CapturedTurn] = []
    for idx, turn in enumerate(transformed_turns):
        rep = reports_by_seq.get(turn.seq_num)
        if rep is None:
            sanitized.append(turn)
            continue
        if any(cause in _PAYLOAD_INDEPENDENT_EVICTIONS for cause in rep.root_causes):
            sanitized.append(turn)
            continue
        ref_seq = (
            rep.compared_to_seq_num
            if rep.compared_to_seq_num is not None
            else (original_turns[idx - 1].seq_num if idx > 0 else None)
        )
        if turn.seq_num in repaired_seqs or (ref_seq is not None and ref_seq in repaired_seqs):
            cleared_tel = replace(
                turn.telemetry,
                cached_tokens=None,
                cache_creation_tokens=None,
                cache_creation_5m_tokens=None,
                cache_creation_1h_tokens=None,
            )
            sanitized.append(replace(turn, telemetry=cleared_tel))
        else:
            sanitized.append(turn)
    return sanitized


def _transform_turns(
    turns: Sequence[CapturedTurn],
    *,
    sort_tools: bool = False,
    canonicalize_schemas: bool = False,
    stabilize_system: bool = False,
) -> list[CapturedTurn]:
    transformed: list[CapturedTurn] = []
    for turn in turns:
        norm = turn.normalized_payload
        if norm is None:
            transformed.append(turn)
            continue

        sys_blocks = norm.system_blocks
        if stabilize_system:
            sys_blocks = tuple(
                SystemBlock(
                    index=blk.index,
                    text=strip_volatile_patterns(blk.text)[0],
                    cache_control=blk.cache_control,
                    sha256=sha256_hex(strip_volatile_patterns(blk.text)[0]),
                )
                for blk in sys_blocks
            )

        tools = norm.tools
        if canonicalize_schemas:
            tools = tuple(
                ToolSpec(
                    name=tool.name,
                    index=tool.index,
                    description=tool.description,
                    parameters_canonical_json=tool.parameters_canonical_json,
                    schema_hash=tool.schema_hash,
                    parameters_raw_json=tool.parameters_canonical_json,
                    raw_schema_hash=tool.schema_hash,
                )
                for tool in tools
            )
        if sort_tools:
            ordered_tools = sorted(tools, key=lambda t: (t.name, t.schema_hash))
            tools = tuple(
                replace(tool, index=new_idx) for new_idx, tool in enumerate(ordered_tools)
            )

        raw_prefix = build_raw_prefix_bytes(
            sys_blocks,
            tools,
            norm.messages,
            provider=norm.provider,
        )
        new_norm = replace(
            norm,
            system_blocks=sys_blocks,
            tools=tools,
            raw_prefix_bytes=raw_prefix,
            prefix_hash=sha256_hex(raw_prefix),
        )
        transformed.append(replace(turn, normalized_payload=new_norm))
    return transformed


def simulate_what_if(
    turns: Sequence[CapturedTurn],
    *,
    session_id: str | None = None,
    block_size: int = 16,
    input_price_per_mtok: float | None = None,
    ttl_seconds: int | None = None,
) -> SimulationReport:
    """Simulate safe in-memory prefix fixes and cloud cost / TTL trade-offs."""
    ordered = sorted(turns, key=lambda t: t.seq_num)
    baseline = analyze_session(
        ordered,
        session_id=session_id,
        block_size=block_size,
        ttl_seconds=ttl_seconds,
    )

    single_fixes: tuple[tuple[str, str, bool, bool, bool], ...] = (
        (
            "sort_tools",
            "Sort tools[] deterministically by name",
            True,
            False,
            False,
        ),
        (
            "canonicalize_tool_schemas",
            "Canonicalize tool JSON Schema keys (sort_keys=True)",
            False,
            True,
            False,
        ),
        (
            "stabilize_volatile_system",
            "Stabilize volatile timestamps, UUIDs, IDs, and counters in system_blocks",
            False,
            False,
            True,
        ),
    )

    impacts: list[FixImpact] = []
    for fix_id, desc, do_sort, do_canon, do_stab in single_fixes:
        sim_turns = _transform_turns(
            ordered,
            sort_tools=do_sort,
            canonicalize_schemas=do_canon,
            stabilize_system=do_stab,
        )
        sim_turns = _sanitize_counterfactual_telemetry(ordered, sim_turns, baseline)
        sim_analysis = analyze_session(
            sim_turns,
            session_id=session_id,
            block_size=block_size,
            ttl_seconds=ttl_seconds,
        )
        impacts.append(
            FixImpact(
                fix_id=fix_id,
                description=desc,
                simulated_prefix_reuse_rate=sim_analysis.prefix_reuse_rate,
                simulated_wasted_tokens=sim_analysis.wasted_recompute_tokens,
                tokens_rescued=max(
                    0, baseline.wasted_recompute_tokens - sim_analysis.wasted_recompute_tokens
                ),
                blocks_rescued=max(
                    0, baseline.invalidated_blocks - sim_analysis.invalidated_blocks
                ),
            )
        )

    combined_turns = _transform_turns(
        ordered,
        sort_tools=True,
        canonicalize_schemas=True,
        stabilize_system=True,
    )
    combined_turns = _sanitize_counterfactual_telemetry(ordered, combined_turns, baseline)
    combined = analyze_session(
        combined_turns,
        session_id=session_id,
        block_size=block_size,
        ttl_seconds=ttl_seconds,
    )

    tokens_rescued = max(0, baseline.wasted_recompute_tokens - combined.wasted_recompute_tokens)
    blocks_rescued = max(0, baseline.invalidated_blocks - combined.invalidated_blocks)

    sample_turn = ordered[0] if ordered else None
    pricing = (
        resolve_pricing(
            sample_turn.model,
            sample_turn.provider,
            input_price_per_mtok=input_price_per_mtok,
        )
        if sample_turn is not None
        else None
    )
    ttl_sim = _simulate_ttl_5m_vs_1h(ordered, pricing)

    est_actual_cost: float | None = None
    est_wasted_cost: float | None = None
    est_sim_cost: float | None = None
    est_savings: float | None = None
    if pricing is not None:
        unit = pricing.input_per_mtok_usd / 1_000_000.0
        read_unit = unit * pricing.cache_read_multiplier
        actual_cost_sum = 0.0
        turns_by_seq = {t.seq_num: t for t in ordered}
        for idx, turn in enumerate(ordered):
            tel = turn.telemetry
            has_backend_cache = (
                tel.cached_tokens is not None
                or tel.cache_creation_tokens is not None
                or tel.cache_creation_5m_tokens is not None
                or tel.cache_creation_1h_tokens is not None
            )
            turn_prompt = _turn_prompt_tokens(turn)
            if has_backend_cache:
                actual_cost_sum += calculate_turn_input_cost_usd(
                    tel,
                    pricing,
                    fallback_prompt_tokens=turn_prompt,
                )
            else:
                if idx == 0:
                    turn_reused = 0
                else:
                    rep = baseline.turn_reports[idx - 1]
                    is_evicted = (
                        rep.evicted_tokens > 0
                        or RootCauseCode.INTERLEAVED_REQUEST_EVICTION in rep.root_causes
                    )
                    ref_turn = (
                        turns_by_seq.get(rep.compared_to_seq_num, ordered[idx - 1])
                        if rep.compared_to_seq_num is not None
                        else ordered[idx - 1]
                    )
                    ref_cap = _turn_prompt_tokens(ref_turn)
                    turn_reused = (
                        0
                        if is_evicted
                        else min(rep.alignment.reusable_blocks * block_size, ref_cap, turn_prompt)
                    )
                actual_cost_sum += (
                    max(0, turn_prompt - turn_reused) * unit + turn_reused * read_unit
                )
        est_actual_cost = round(actual_cost_sum, 6)
        raw_savings = min(est_actual_cost, max(0.0, tokens_rescued * (unit - read_unit)))
        est_savings = round(raw_savings, 6)
        est_sim_cost = round(max(0.0, est_actual_cost - est_savings), 6)
        wasted_plus_evicted = baseline.wasted_recompute_tokens + baseline.total_evicted_tokens
        est_wasted_cost = round(wasted_plus_evicted * (unit - read_unit), 6)

    return SimulationReport(
        session_id=baseline.session_id,
        block_size=block_size,
        baseline_prefix_reuse_rate=baseline.prefix_reuse_rate,
        simulated_prefix_reuse_rate=combined.prefix_reuse_rate,
        baseline_wasted_tokens=baseline.wasted_recompute_tokens,
        simulated_wasted_tokens=combined.wasted_recompute_tokens,
        baseline_invalidated_blocks=baseline.invalidated_blocks,
        simulated_invalidated_blocks=combined.invalidated_blocks,
        tokens_rescued=tokens_rescued,
        blocks_rescued=blocks_rescued,
        is_estimated=baseline.is_estimated or combined.is_estimated,
        fix_impacts=tuple(impacts),
        pricing_model=None if pricing is None else pricing.model_family,
        pricing_as_of=None if pricing is None else pricing.pricing_as_of,
        input_price_per_mtok_usd=None if pricing is None else pricing.input_per_mtok_usd,
        est_actual_cost_usd=est_actual_cost,
        est_wasted_cost_usd=est_wasted_cost,
        est_simulated_cost_usd=est_sim_cost,
        est_savings_usd=est_savings,
        ttl_simulation=ttl_sim,
    )


__all__ = [
    "FixImpact",
    "SimulationReport",
    "TTLSimulation",
    "simulate_what_if",
]
