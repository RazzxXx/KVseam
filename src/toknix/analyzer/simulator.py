"""Offline What-If simulator quantifying savings from deterministic prefix fixes."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from toknix.analyzer.diagnostics import analyze_session, strip_volatile_patterns
from toknix.models import (
    CapturedTurn,
    SystemBlock,
    ToolSpec,
    build_raw_prefix_bytes,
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
        }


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
) -> SimulationReport:
    """Simulate safe in-memory prefix fixes without touching storage or network."""
    baseline = analyze_session(turns, session_id=session_id, block_size=block_size)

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
            turns,
            sort_tools=do_sort,
            canonicalize_schemas=do_canon,
            stabilize_system=do_stab,
        )
        sim_analysis = analyze_session(sim_turns, session_id=session_id, block_size=block_size)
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
        turns,
        sort_tools=True,
        canonicalize_schemas=True,
        stabilize_system=True,
    )
    combined = analyze_session(combined_turns, session_id=session_id, block_size=block_size)

    return SimulationReport(
        session_id=baseline.session_id,
        block_size=block_size,
        baseline_prefix_reuse_rate=baseline.prefix_reuse_rate,
        simulated_prefix_reuse_rate=combined.prefix_reuse_rate,
        baseline_wasted_tokens=baseline.wasted_recompute_tokens,
        simulated_wasted_tokens=combined.wasted_recompute_tokens,
        baseline_invalidated_blocks=baseline.invalidated_blocks,
        simulated_invalidated_blocks=combined.invalidated_blocks,
        tokens_rescued=max(0, baseline.wasted_recompute_tokens - combined.wasted_recompute_tokens),
        blocks_rescued=max(0, baseline.invalidated_blocks - combined.invalidated_blocks),
        is_estimated=baseline.is_estimated or combined.is_estimated,
        fix_impacts=tuple(impacts),
    )


__all__ = [
    "FixImpact",
    "SimulationReport",
    "simulate_what_if",
]
