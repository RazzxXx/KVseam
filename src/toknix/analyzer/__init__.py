"""Deterministic KV-cache root-cause analyzer and What-If simulator."""

from toknix.analyzer.diagnostics import (
    SessionAnalysis,
    analyze_session,
    compute_block_alignment,
    diff_turns,
    strip_volatile_patterns,
)
from toknix.analyzer.loader import load_session_turns
from toknix.analyzer.simulator import (
    FixImpact,
    SimulationReport,
    simulate_what_if,
)

__all__ = [
    "FixImpact",
    "SessionAnalysis",
    "SimulationReport",
    "analyze_session",
    "compute_block_alignment",
    "diff_turns",
    "load_session_turns",
    "simulate_what_if",
    "strip_volatile_patterns",
]
