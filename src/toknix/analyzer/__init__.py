"""Deterministic KV-cache root-cause analyzer, pricing, and What-If simulator."""

from toknix.analyzer.claude_audit import (
    ClaudeAuditReport,
    ClaudeLaneStats,
    ClaudeSessionAudit,
    audit_claude_transcripts,
    discover_claude_transcripts,
)
from toknix.analyzer.diagnostics import (
    SessionAnalysis,
    analyze_session,
    compute_block_alignment,
    diff_turns,
    strip_volatile_patterns,
)
from toknix.analyzer.loader import load_session_turns
from toknix.analyzer.pricing import (
    PRICING_AS_OF,
    ModelPricing,
    calculate_turn_input_cost_usd,
    resolve_pricing,
)
from toknix.analyzer.simulator import (
    FixImpact,
    SimulationReport,
    TTLSimulation,
    simulate_what_if,
)

__all__ = [
    "ClaudeAuditReport",
    "ClaudeLaneStats",
    "ClaudeSessionAudit",
    "FixImpact",
    "ModelPricing",
    "PRICING_AS_OF",
    "SessionAnalysis",
    "SimulationReport",
    "TTLSimulation",
    "analyze_session",
    "audit_claude_transcripts",
    "compute_block_alignment",
    "diff_turns",
    "discover_claude_transcripts",
    "load_session_turns",
    "calculate_turn_input_cost_usd",
    "resolve_pricing",
    "simulate_what_if",
    "strip_volatile_patterns",
]
