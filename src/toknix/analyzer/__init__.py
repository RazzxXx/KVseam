"""Deterministic KV-cache root-cause analyzer, pricing, and What-If simulator."""

from toknix.analyzer.diagnostics import (
    SessionAnalysis,
    analyze_session,
    compute_block_alignment,
    diff_turns,
    strip_volatile_patterns,
)
from toknix.analyzer.loader import load_session_turns
from toknix.analyzer.pricing import PRICING_AS_OF, ModelPricing, resolve_pricing
from toknix.analyzer.simulator import (
    FixImpact,
    SimulationReport,
    TTLSimulation,
    simulate_what_if,
)

__all__ = [
    "FixImpact",
    "ModelPricing",
    "PRICING_AS_OF",
    "SessionAnalysis",
    "SimulationReport",
    "TTLSimulation",
    "analyze_session",
    "compute_block_alignment",
    "diff_turns",
    "load_session_turns",
    "resolve_pricing",
    "simulate_what_if",
    "strip_volatile_patterns",
]
