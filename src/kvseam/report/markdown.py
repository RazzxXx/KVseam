"""Fork-safe Markdown summary formatter for ``kvseam gate`` and CI step summaries."""

from __future__ import annotations

from collections.abc import Sequence

from kvseam.analyzer import SessionAnalysis, SimulationReport
from kvseam.models import RootCauseCode


def _fmt_pct(value: float | None) -> str:
    return f"{value * 100:.1f}%" if value is not None else "-"


def render_gate_markdown(
    analysis: SessionAnalysis,
    simulation: SimulationReport,
    *,
    passed: bool,
    failures: Sequence[str] = (),
    min_prefix_reuse: float = 0.85,
    min_backend_hit_rate: float | None = None,
    max_tool_drift: int | None = None,
) -> str:
    """Render a clean Markdown gate report suitable for ``GITHUB_STEP_SUMMARY``."""
    status = "PASS" if passed else "FAIL"
    top_cause = analysis.root_cause_counts[0][0].value if analysis.root_cause_counts else "none"
    top_count = analysis.root_cause_counts[0][1] if analysis.root_cause_counts else 0
    mode_note = " (estimated)" if analysis.is_estimated else ""
    backend_hit = _fmt_pct(analysis.backend_cache_hit_rate)
    backend_limit = (
        f" (min `{_fmt_pct(min_backend_hit_rate)}`)" if min_backend_hit_rate is not None else ""
    )
    tool_limit = "unlimited" if max_tool_drift is None else str(max_tool_drift)

    cost_line = (
        f"est. ${simulation.est_savings_usd:.4f} saved "
        f"(actual ${simulation.est_actual_cost_usd:.4f}, as of {simulation.pricing_as_of})"
        if (simulation.est_savings_usd is not None and simulation.est_actual_cost_usd is not None)
        else "Local inference ($0 API cost)"
    )
    ttl_sim = simulation.ttl_simulation
    ttl_line = (
        f"`{ttl_sim.recommendation}` (rewrites 5m={ttl_sim.rewrites_5m}, 1h={ttl_sim.rewrites_1h})"
        if ttl_sim is not None
        else "-"
    )

    lines = [
        f"## KVSeam KV-Cache Gate: {status}",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Session | `{analysis.session_id}` ({analysis.turn_count} turns) |",
        f"| Theoretical Prefix Overlap | {_fmt_pct(analysis.prefix_reuse_rate)}{mode_note} "
        f"(min `{_fmt_pct(min_prefix_reuse)}`) |",
        f"| Backend Cache Hit Rate | {backend_hit}{backend_limit} |",
        f"| Wasted / Evicted Tokens | {analysis.wasted_recompute_tokens} prefix / "
        f"{analysis.total_evicted_tokens} evicted "
        f"({analysis.invalidated_blocks} blocks @ {analysis.block_size} tok/blk) |",
        f"| Top Root Cause | `{top_cause}` ({top_count}) |",
        f"| Max Tool Drift | `{tool_limit}` |",
        f"| Healed Turns | {analysis.healed_turns} |",
        f"| What-If Rescued | {simulation.tokens_rescued} tokens / "
        f"{simulation.blocks_rescued} blocks "
        f"({_fmt_pct(simulation.baseline_prefix_reuse_rate)} -> "
        f"{_fmt_pct(simulation.simulated_prefix_reuse_rate)}) |",
        f"| Est. Cost / Savings | {cost_line} |",
        f"| TTL 5m vs 1h | {ttl_line} |",
        "",
    ]

    if failures:
        lines.append("### Threshold Violations")
        lines.append("")
        for msg in failures:
            lines.append(f"- {msg}")
        lines.append("")

    culprits = [rep for rep in analysis.turn_reports if rep.root_causes != (RootCauseCode.NONE,)]
    if culprits:
        lines.append("### Flagged Turns")
        lines.append("")
        lines.append("| Turn | Root Causes | JSONPath | Wasted | Evicted | Summary |")
        lines.append("| --- | --- | --- | ---: | ---: | --- |")
        for rep in culprits:
            causes = ", ".join(c.value for c in rep.root_causes)
            jpath = f"`{rep.json_path}`" if rep.json_path else "-"
            wasted = rep.alignment.wasted_recompute_tokens
            lines.append(
                f"| #{rep.seq_num} | `{causes}` | {jpath} | {wasted} "
                f"| {rep.evicted_tokens} | {rep.summary} |"
            )
        lines.append("")

    return "\n".join(lines)


__all__ = ["render_gate_markdown"]
