"""Rich live dashboard renderer for ``kvseam proxy --live`` and ``kvseam watch``."""

from __future__ import annotations

from collections.abc import Sequence

from rich.console import Group
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from kvseam.analyzer import SimulationReport, analyze_session, simulate_what_if
from kvseam.models import CapturedTurn, RootCauseCode, TokenCountMode
from kvseam.report.terminal import sanitize_terminal_text


def _safe_markup(value: str) -> str:
    return rich_escape(sanitize_terminal_text(value))


def _fmt_pct(value: float | None) -> str:
    return f"{value * 100:.1f}%" if value is not None else "-"


def _fmt_ms(value: float | None) -> str:
    return f"{value:.1f}ms" if value is not None else "-"


def _token_provenance_label(turns: Sequence[CapturedTurn]) -> str:
    if not turns:
        return "awaiting turns"
    modes = sorted({t.telemetry.token_count_mode.value for t in turns})
    if TokenCountMode.ESTIMATED_CHAR_HEURISTIC.value in modes:
        return f"{', '.join(modes)} (estimated boundaries)"
    return ", ".join(modes)


def render_live_dashboard(
    turns: Sequence[CapturedTurn],
    *,
    session_id: str,
    target_label: str,
    block_size: int = 16,
    input_price_per_mtok: float | None = None,
    ttl_seconds: int | None = None,
    heal: bool = False,
    redact: bool = False,
    max_rows: int = 10,
    include_simulation: bool = True,
    simulation: SimulationReport | None = None,
) -> Group:
    """Build a Rich renderable summarizing live KV-cache telemetry for *turns*."""
    ordered = sorted(turns, key=lambda t: t.seq_num)
    analysis = analyze_session(
        ordered,
        session_id=session_id,
        block_size=block_size,
        ttl_seconds=ttl_seconds,
    )
    active_sim = simulation
    if active_sim is None and include_simulation:
        active_sim = simulate_what_if(
            ordered,
            session_id=session_id,
            block_size=block_size,
            input_price_per_mtok=input_price_per_mtok,
            ttl_seconds=ttl_seconds,
        )

    mode_flags: list[str] = []
    if heal:
        mode_flags.append("[green]HEAL[/green]")
    if redact or analysis.redacted_turns > 0:
        mode_flags.append("[yellow]REDACT[/yellow]")
    mode_str = " ".join(mode_flags) if mode_flags else "[dim]PASSTHROUGH[/dim]"

    hdr_text = (
        f"[bold]Session:[/bold] {_safe_markup(analysis.session_id)}   "
        f"[bold]Target:[/bold] {_safe_markup(target_label)}   "
        f"[bold]Mode:[/bold] {mode_str}\n"
        f"[bold]Tokens:[/bold]  {_token_provenance_label(ordered)}   "
        f"[bold]Block Size:[/bold] {block_size} tok"
    )
    header = Panel(hdr_text, title="kvseam live dashboard", border_style="cyan")

    cached_val = (
        str(analysis.backend_cached_tokens) if analysis.backend_cached_tokens is not None else "-"
    )
    savings_val = (
        f"est. ${active_sim.est_savings_usd:.4f}"
        if (active_sim is not None and active_sim.est_savings_usd is not None)
        else ("-" if active_sim is None else "Local / $0")
    )
    kpi_table = Table(expand=True, show_header=True, header_style="bold cyan")
    kpi_table.add_column("Turns", justify="right")
    kpi_table.add_column("Theoretical Overlap", justify="right")
    kpi_table.add_column("Backend Hit Rate", justify="right")
    kpi_table.add_column("Cached / Evicted", justify="right")
    kpi_table.add_column("Wasted Prefill", justify="right")
    kpi_table.add_column("TTFT p50 / p95", justify="right")
    kpi_table.add_column("Est. Savings", justify="right")
    kpi_table.add_row(
        str(analysis.turn_count),
        _fmt_pct(analysis.prefix_reuse_rate),
        _fmt_pct(analysis.backend_cache_hit_rate),
        f"{cached_val} / {analysis.total_evicted_tokens} tok",
        f"{analysis.wasted_recompute_tokens} tok ({analysis.invalidated_blocks} blk)",
        f"{_fmt_ms(analysis.ttft_p50_ms)} / {_fmt_ms(analysis.ttft_p95_ms)}",
        savings_val,
    )
    kpi_panel = Panel(kpi_table, title="Live KPIs", border_style="blue")

    reports_by_seq = {rep.seq_num: rep for rep in analysis.turn_reports}
    turns_table = Table(expand=True, show_header=True, header_style="bold")
    turns_table.add_column("#", justify="right", no_wrap=True)
    turns_table.add_column("Model", overflow="ellipsis", max_width=24)
    turns_table.add_column("TTFT", justify="right", no_wrap=True)
    turns_table.add_column("Cache", justify="right", no_wrap=True)
    turns_table.add_column("Root Cause")
    turns_table.add_column("Flags")

    recent = ordered[-max_rows:] if max_rows > 0 else ordered
    if not recent:
        turns_table.add_row("-", "-", "-", "-", Text("waiting for traffic...", style="dim"), "-")
    else:
        for turn in recent:
            tel = turn.telemetry
            c_str = str(tel.cached_tokens) if tel.cached_tokens is not None else "-"
            p_str = str(tel.prompt_tokens) if tel.prompt_tokens is not None else "-"
            rep = reports_by_seq.get(turn.seq_num)
            cause_str = "baseline" if rep is None else ", ".join(c.value for c in rep.root_causes)
            flags: list[str] = []
            if turn.healed:
                flags.append("[healed]")
            if turn.redacted:
                flags.append("[redacted]")
            if turn.proxy_error:
                flags.append("[fail-open]")
            turns_table.add_row(
                str(turn.seq_num),
                Text(sanitize_terminal_text(turn.model or "-")),
                _fmt_ms(turn.ttft_ms),
                f"{c_str}/{p_str}",
                Text(sanitize_terminal_text(cause_str)),
                Text(sanitize_terminal_text(" ".join(flags) or "-")),
            )
    turns_panel = Panel(turns_table, title=f"Recent Turns (last {max_rows})", border_style="white")

    flagged = [rep for rep in analysis.turn_reports if rep.root_causes != (RootCauseCode.NONE,)]
    if flagged:
        latest = flagged[-1]
        codes = ", ".join(c.value for c in latest.root_causes)
        alert_body = Text()
        alert_body.append(
            f"Turn #{latest.seq_num} [{sanitize_terminal_text(codes)}]: ",
            style="bold yellow",
        )
        alert_body.append(f"{sanitize_terminal_text(latest.summary)}\n")
        alert_body.append("Fix: ", style="bold green")
        alert_body.append(sanitize_terminal_text(latest.recommendation))
        alert_panel = Panel(alert_body, title="Latest Root-Cause Alert", border_style="yellow")
    else:
        alert_panel = Panel(
            "[green]No KV-cache invalidations detected so far.[/green]",
            title="Latest Root-Cause Alert",
            border_style="green",
        )

    return Group(header, kpi_panel, turns_panel, alert_panel)


__all__ = ["render_live_dashboard"]
