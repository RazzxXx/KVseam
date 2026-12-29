"""CLI entrypoint for KVSeam."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from rich.console import Console
from rich.live import Live
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from kvseam import __version__
from kvseam.analyzer import (
    SimulationReport,
    analyze_session,
    audit_claude_transcripts,
    diff_turns,
    load_session_turns,
    simulate_what_if,
)
from kvseam.models import CapturedTurn, RootCauseCode
from kvseam.proxy import (
    ProxyConfig,
    create_proxy_app,
    run_doctor_probe,
    run_wrapped_command,
    sanitize_upstream_url,
    validate_upstream_url,
)
from kvseam.report import (
    generate_demo_report,
    render_gate_markdown,
    render_live_dashboard,
    sanitize_terminal_text,
    write_xray_report,
)
from kvseam.store import read_turns_readonly

app = typer.Typer(
    name="kvseam",
    help="Local-first debugger for KV-cache / prefix caching and tool-schema drift.",
    no_args_is_help=True,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"kvseam {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show KVSeam version and exit.",
    ),
) -> None:
    """KVSeam CLI entrypoint."""


def _safe_markup(value: str) -> str:
    return rich_escape(sanitize_terminal_text(value))


def render_proxy_banner(config: ProxyConfig, console: Console) -> None:
    """Render a concise startup banner showing proxy endpoints and usage hints."""
    local_base = f"http://{_safe_markup(config.host)}:{config.port}"
    heal_parts: list[str] = []
    if config.heal:
        heal_parts.append("enabled")
    if config.heal_volatile_system:
        heal_parts.append("volatile-system")
    if config.pin_cache_key:
        heal_parts.append("pin-cache-key")
    heal_line = f"[green]{', '.join(heal_parts)}[/green]" if heal_parts else "disabled"
    redact_line = "[yellow]enabled[/yellow]" if config.redact else "disabled"
    safe_upstream = _safe_markup(
        sanitize_upstream_url(config.upstream_url, redact_all_query=config.redact)
    )
    body = (
        f"[bold]Local Proxy:[/bold]  {local_base}\n"
        f"[bold]Upstream:[/bold]     {safe_upstream}\n"
        f"[bold]SQLite DB:[/bold]    {_safe_markup(str(config.db_path))}\n"
        f"[bold]Session ID:[/bold]   {_safe_markup(config.session_id)}\n"
        f"[bold]Auto-Heal:[/bold]    {heal_line}\n"
        f"[bold]Redact Mode:[/bold]  {redact_line}\n\n"
        f"[dim]Point your client at KVSeam:[/dim]\n"
        f"  OPENAI_BASE_URL={local_base}/v1\n"
        f"  ANTHROPIC_BASE_URL={local_base}"
    )
    console.print(Panel(body, title=f"kvseam proxy v{__version__}", border_style="cyan"))


def render_turn_summary(turn: CapturedTurn, console: Console) -> None:
    """Print a compact one-line telemetry summary for a captured turn."""
    tel = turn.telemetry
    ttft_str = f"{turn.ttft_ms:.1f}ms" if turn.ttft_ms is not None else "-"
    prompt_str = str(tel.prompt_tokens) if tel.prompt_tokens is not None else "-"
    cached_str = str(tel.cached_tokens) if tel.cached_tokens is not None else "-"
    ratio = tel.cache_hit_ratio
    metric_tag = f"{ratio * 100:.0f}%" if ratio is not None else tel.token_count_mode.value
    mode_tag = "sse" if turn.streamed else "json"
    model_str = _safe_markup(turn.model or "-")
    heal_tag = (
        f" [green][healed:{_safe_markup(','.join(turn.heal_actions))}][/green]"
        if turn.healed
        else ""
    )
    redact_tag = " [yellow][redacted][/yellow]" if turn.redacted else ""
    err_suffix = (
        f" [yellow]fail-open({_safe_markup(turn.proxy_error)})[/yellow]" if turn.proxy_error else ""
    )
    console.print(
        f"[bold]#{turn.seq_num}[/bold] [{turn.status_code}] {turn.provider.value} "
        f"{model_str} ({mode_tag}) ttft={ttft_str} total={turn.total_latency_ms:.1f}ms "
        f"cache={cached_str}/{prompt_str} [{metric_tag}]{heal_tag}{redact_tag}{err_suffix}"
    )


@app.command("proxy")
def proxy_cmd(
    upstream: str = typer.Option(
        ...,
        "--upstream",
        help="Upstream LLM base URL (e.g. http://127.0.0.1:11434 or https://api.openai.com).",
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Local interface to bind."),
    port: int = typer.Option(8787, "--port", help="Local port to bind."),
    db: Annotated[
        Path,
        typer.Option(
            "--db",
            help="Path to the SQLite WAL session database.",
        ),
    ] = Path("session.sqlite"),
    session: str | None = typer.Option(
        None,
        "--session",
        help="Session identifier (defaults to UTC timestamped id).",
    ),
    heal: Annotated[
        bool,
        typer.Option(
            "--heal",
            help=(
                "Opt-in safe normalization "
                "(sort tools, canonicalize schemas, preserve breakpoints)."
            ),
        ),
    ] = False,
    heal_volatile_system: Annotated[
        bool,
        typer.Option(
            "--heal-volatile-system",
            help="Opt-in surgical healer: stabilize volatile header lines inside system prompts.",
        ),
    ] = False,
    pin_cache_key: Annotated[
        str | None,
        typer.Option(
            "--pin-cache-key",
            help="Opt-in surgical healer: pin prompt_cache_key on OpenAI Chat/Responses.",
        ),
    ] = None,
    redact: Annotated[
        bool,
        typer.Option(
            "--redact",
            help="Strip prompt/message/tool plaintext before writing to SQLite or JSONL.",
        ),
    ] = False,
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help="Render a live Rich dashboard (auto-falls back to line logs if non-TTY).",
        ),
    ] = False,
) -> None:
    """Run the fail-open HTTP/SSE capture proxy in front of an LLM upstream."""
    session_id = session or f"sess-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
    console = Console()
    use_live = live and sys.stdout.isatty()
    any_heal = heal or heal_volatile_system or bool(pin_cache_key)
    safe_upstream = sanitize_upstream_url(upstream, redact_all_query=redact)
    captured_lock = threading.Lock()
    captured_turns: list[CapturedTurn] = []
    live_ctx: Live | None = None
    last_render_mono = 0.0
    last_sim_mono = 0.0
    cached_sim: SimulationReport | None = None
    pending_timer: threading.Timer | None = None
    min_render_interval = 0.25
    min_sim_interval = 2.0

    def _flush_live_dashboard() -> None:
        nonlocal last_render_mono, last_sim_mono, cached_sim, pending_timer
        if not use_live or live_ctx is None:
            return
        with captured_lock:
            pending_timer = None
            snapshot = list(captured_turns)
            now = time.monotonic()
            need_sim = cached_sim is None or (now - last_sim_mono) >= min_sim_interval
            sim_to_use = cached_sim
            last_render_mono = now
        if need_sim:
            sim_to_use = simulate_what_if(snapshot, session_id=session_id)
            with captured_lock:
                cached_sim = sim_to_use
                last_sim_mono = time.monotonic()
        live_ctx.update(
            render_live_dashboard(
                snapshot,
                session_id=session_id,
                target_label=f"{safe_upstream} -> {db}",
                heal=any_heal,
                redact=redact,
                include_simulation=False,
                simulation=sim_to_use,
            ),
            refresh=True,
        )

    def _on_turn(turn: CapturedTurn) -> None:
        nonlocal pending_timer
        if use_live and live_ctx is not None:
            should_flush = False
            with captured_lock:
                captured_turns.append(turn)
                now = time.monotonic()
                if len(captured_turns) == 1 or (now - last_render_mono) >= min_render_interval:
                    if pending_timer is not None:
                        pending_timer.cancel()
                        pending_timer = None
                    should_flush = True
                elif pending_timer is None:
                    delay = max(0.05, min_render_interval - (now - last_render_mono))
                    timer = threading.Timer(delay, _flush_live_dashboard)
                    timer.daemon = True
                    pending_timer = timer
                    timer.start()
            if should_flush:
                _flush_live_dashboard()
            return
        render_turn_summary(turn, console)

    config = ProxyConfig(
        upstream_url=upstream,
        host=host,
        port=port,
        db_path=db,
        session_id=session_id,
        on_turn_captured=_on_turn,
        heal=heal,
        redact=redact,
        heal_volatile_system=heal_volatile_system,
        pin_cache_key=pin_cache_key,
    )
    try:
        proxy_app = create_proxy_app(config)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if use_live:
        initial = render_live_dashboard(
            (),
            session_id=session_id,
            target_label=f"{safe_upstream} -> {db}",
            heal=any_heal,
            redact=redact,
            include_simulation=False,
        )
        with Live(initial, console=console, refresh_per_second=4, screen=False) as active_live:
            live_ctx = active_live
            try:
                uvicorn.run(proxy_app, host=host, port=port, log_level="warning")
            finally:
                live_ctx = None
                with captured_lock:
                    if pending_timer is not None:
                        pending_timer.cancel()
                        pending_timer = None
        return
    if live and not sys.stdout.isatty():
        console.print("[dim]--live requested on non-TTY stdout; falling back to line logs.[/dim]")
    render_proxy_banner(config, console)
    uvicorn.run(proxy_app, host=host, port=port, log_level="warning")


def _fmt_pct(value: float | None) -> str:
    return f"{value * 100:.1f}%" if value is not None else "-"


def _fmt_ms(value: float | None) -> str:
    return f"{value:.1f}ms" if value is not None else "-"


@app.command("analyze")
def analyze_cmd(
    source: Annotated[Path, typer.Argument(help="SQLite database or JSONL trace file.")],
    session: Annotated[str | None, typer.Option("--session", help="Session ID to analyze.")] = None,
    block_size: Annotated[
        int, typer.Option("--block-size", help="KV-cache block size in tokens (16, 32, 64).")
    ] = 16,
    ttl_seconds: Annotated[
        int | None, typer.Option("--ttl-seconds", help="Override expected cache TTL in seconds.")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Analyze prefix caching efficiency and rank KV-cache invalidation root causes."""
    try:
        resolved_session, turns = load_session_turns(source, session_id=session)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    analysis = analyze_session(
        turns,
        session_id=resolved_session,
        block_size=block_size,
        ttl_seconds=ttl_seconds,
    )
    if as_json:
        typer.echo(json.dumps(analysis.to_dict(), indent=2))
        return

    console = Console()
    est_note = " [yellow](estimated block boundaries)[/yellow]" if analysis.is_estimated else ""
    cached_val = (
        str(analysis.backend_cached_tokens) if analysis.backend_cached_tokens is not None else "-"
    )
    prompt_val = (
        str(analysis.backend_prompt_tokens) if analysis.backend_prompt_tokens is not None else "-"
    )
    summary_body = (
        f"[bold]Session:[/bold]           {_safe_markup(analysis.session_id)} "
        f"({analysis.turn_count} turns)\n"
        f"[bold]Theoretical Prefix Overlap:[/bold] {_fmt_pct(analysis.prefix_reuse_rate)}"
        f"{est_note}\n"
        f"[bold]Backend Cache Hit Rate:[/bold]     {_fmt_pct(analysis.backend_cache_hit_rate)} "
        f"(cached={cached_val} / prompt={prompt_val})\n"
        f"[bold]Wasted / Evicted:[/bold]  {analysis.wasted_recompute_tokens} tok (prefix) | "
        f"{analysis.total_evicted_tokens} tok (backend) | "
        f"{analysis.invalidated_blocks} blk @ {analysis.block_size} tok/blk\n"
        f"[bold]TTFT p50 / p95:[/bold]    {_fmt_ms(analysis.ttft_p50_ms)} / "
        f"{_fmt_ms(analysis.ttft_p95_ms)}\n"
        f"[bold]Healed Turns:[/bold]      {analysis.healed_turns}"
    )
    console.print(Panel(summary_body, title="kvseam analyze", border_style="cyan"))

    table = Table(title="Root-Cause Ranking")
    table.add_column("Root Cause", style="bold")
    table.add_column("Count", justify="right")
    if analysis.root_cause_counts:
        for code, count in analysis.root_cause_counts:
            table.add_row(code.value, str(count))
    else:
        table.add_row("none", "0")
    console.print(table)


@app.command("diff")
def diff_cmd(
    source: Annotated[Path, typer.Argument(help="SQLite database or JSONL trace file.")],
    seq_a: Annotated[int, typer.Argument(help="Reference turn sequence number.")],
    seq_b: Annotated[int, typer.Argument(help="Target turn sequence number.")],
    session: Annotated[str | None, typer.Option("--session", help="Session ID to inspect.")] = None,
    block_size: Annotated[
        int, typer.Option("--block-size", help="KV-cache block size in tokens.")
    ] = 16,
) -> None:
    """Show exact block/token/field divergence between two captured turns."""
    try:
        resolved_session, turns = load_session_turns(source, session_id=session)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    by_seq = {t.seq_num: t for t in turns}
    if seq_a not in by_seq or seq_b not in by_seq:
        typer.echo(
            f"Error: Turn seq {seq_a} or {seq_b} not found in session '{resolved_session}'.",
            err=True,
        )
        raise typer.Exit(code=1)

    report = diff_turns(by_seq[seq_a], by_seq[seq_b], block_size=block_size)
    al = report.alignment
    console = Console()
    est_tag = "estimated" if al.is_estimated else al.token_count_mode.value
    causes = ", ".join(c.value for c in report.root_causes)
    body = (
        f"[bold]Session:[/bold]       {_safe_markup(resolved_session)} (#{seq_a} -> #{seq_b})\n"
        f"[bold]Root Causes:[/bold]   {_safe_markup(causes)}\n"
        f"[bold]Section/Field:[/bold] {_safe_markup(al.culprit_section or '-')} / "
        f"{_safe_markup(report.culprit_field or '-')}\n"
        f"[bold]JSONPath:[/bold]      {_safe_markup(report.json_path or '-')}\n"
        f"[bold]Boundary:[/bold]      byte={al.first_divergent_byte} "
        f"token={al.first_divergent_token} block={al.first_divergent_block} "
        f"(size={al.block_size}, {est_tag})\n"
        f"[bold]Blocks:[/bold]        reusable={al.reusable_blocks} "
        f"invalidated={al.invalidated_blocks} total={al.total_blocks} "
        f"wasted={al.wasted_recompute_tokens} tok (prefix) | "
        f"evicted={report.evicted_tokens} tok (backend)\n"
        f"[bold]Summary:[/bold]       {_safe_markup(report.summary)}\n"
        f"[bold]Fix:[/bold]           {_safe_markup(report.recommendation)}"
    )
    if report.diff_snippet_before is not None or report.diff_snippet_after is not None:
        body += (
            f"\n\n[red]- Before:[/red] {_safe_markup(report.diff_snippet_before or '')}\n"
            f"[green]+ After:[/green]  {_safe_markup(report.diff_snippet_after or '')}"
        )
    console.print(Panel(body, title=f"kvseam diff #{seq_a} -> #{seq_b}", border_style="yellow"))


@app.command("simulate")
def simulate_cmd(
    source: Annotated[Path, typer.Argument(help="SQLite database or JSONL trace file.")],
    session: Annotated[
        str | None, typer.Option("--session", help="Session ID to simulate.")
    ] = None,
    block_size: Annotated[
        int, typer.Option("--block-size", help="KV-cache block size in tokens.")
    ] = 16,
    input_price: Annotated[
        float | None,
        typer.Option("--input-price", help="Override input price in USD per 1M tokens."),
    ] = None,
    ttl_seconds: Annotated[
        int | None, typer.Option("--ttl-seconds", help="Override expected cache TTL in seconds.")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Run offline What-If simulation of deterministic prefix fixes (no network/API cost)."""
    try:
        resolved_session, turns = load_session_turns(source, session_id=session)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    sim = simulate_what_if(
        turns,
        session_id=resolved_session,
        block_size=block_size,
        input_price_per_mtok=input_price,
        ttl_seconds=ttl_seconds,
    )
    if as_json:
        typer.echo(json.dumps(sim.to_dict(), indent=2))
        return

    console = Console()
    est_note = " [yellow](estimated)[/yellow]" if sim.is_estimated else ""
    cost_line = (
        f"est. actual=${sim.est_actual_cost_usd:.4f} | "
        f"wasted=${(sim.est_wasted_cost_usd or 0.0):.4f} | "
        f"savings=${(sim.est_savings_usd or 0.0):.4f} "
        f"(as of {sim.pricing_as_of})"
        if sim.est_actual_cost_usd is not None
        else "Local inference ($0 API cost — pass --input-price to model cloud cost)"
    )
    ttl_line = (
        f"{sim.ttl_simulation.recommendation} — {sim.ttl_simulation.reason}"
        if sim.ttl_simulation is not None
        else "-"
    )
    header = (
        f"[bold]Theoretical Overlap (Baseline):[/bold]  "
        f"{_fmt_pct(sim.baseline_prefix_reuse_rate)} "
        f"(wasted={sim.baseline_wasted_tokens} tok, "
        f"{sim.baseline_invalidated_blocks} blk){est_note}\n"
        f"[bold]Theoretical Overlap (Simulated):[/bold] "
        f"{_fmt_pct(sim.simulated_prefix_reuse_rate)} "
        f"(wasted={sim.simulated_wasted_tokens} tok, "
        f"{sim.simulated_invalidated_blocks} blk)\n"
        f"[bold]Rescued:[/bold]         [green]{sim.tokens_rescued} tokens / "
        f"{sim.blocks_rescued} blocks[/green]\n"
        f"[bold]Est. Cost:[/bold]       {cost_line}\n"
        f"[bold]TTL 5m vs 1h:[/bold]    {ttl_line}"
    )
    console.print(Panel(header, title="kvseam simulate (What-If)", border_style="green"))

    table = Table(title="Per-Fix Impact")
    table.add_column("Fix", style="bold")
    table.add_column("Reuse After", justify="right")
    table.add_column("Tokens Rescued", justify="right")
    table.add_column("Blocks Rescued", justify="right")
    for impact in sim.fix_impacts:
        table.add_row(
            impact.fix_id,
            _fmt_pct(impact.simulated_prefix_reuse_rate),
            str(impact.tokens_rescued),
            str(impact.blocks_rescued),
        )
    console.print(table)


@app.command("gate")
def gate_cmd(
    source: Annotated[Path, typer.Argument(help="SQLite database or JSONL trace file.")],
    min_prefix_reuse: Annotated[
        float,
        typer.Option(
            "--min-prefix-reuse",
            help="Minimum acceptable theoretical prefix overlap rate (0..1).",
        ),
    ] = 0.85,
    min_backend_hit_rate: Annotated[
        float | None,
        typer.Option(
            "--min-backend-hit-rate",
            help=(
                "Optional minimum backend-reported cache hit rate (0..1). "
                "Fails explicitly if backend cache telemetry is missing."
            ),
        ),
    ] = None,
    max_tool_drift: Annotated[
        int | None,
        typer.Option(
            "--max-tool-drift",
            help="Maximum allowed tool order drift or schema mutation events.",
        ),
    ] = None,
    session: Annotated[str | None, typer.Option("--session", help="Session ID to gate.")] = None,
    block_size: Annotated[
        int, typer.Option("--block-size", help="KV-cache block size in tokens.")
    ] = 16,
    input_price: Annotated[
        float | None,
        typer.Option("--input-price", help="Override input price in USD per 1M tokens."),
    ] = None,
    ttl_seconds: Annotated[
        int | None, typer.Option("--ttl-seconds", help="Override expected cache TTL in seconds.")
    ] = None,
    github_summary: Annotated[
        bool,
        typer.Option(
            "--github-summary",
            help="Append a fork-safe Markdown summary to GITHUB_STEP_SUMMARY if set.",
        ),
    ] = False,
    markdown_out: Annotated[
        Path | None,
        typer.Option("--markdown-out", help="Write the Markdown gate summary to a local file."),
    ] = None,
    fail_on_break: Annotated[
        bool,
        typer.Option(
            "--fail-on-break",
            help="Fail (exit 1) if any non-ignored KV-cache root cause is detected.",
        ),
    ] = False,
    ignore_compaction: Annotated[
        bool,
        typer.Option(
            "--ignore-compaction",
            help="Ignore history_prefix_shift when evaluating --fail-on-break.",
        ),
    ] = False,
) -> None:
    """Enforce deterministic CI thresholds (exit 0=pass, 1=fail, 2=insufficient data)."""
    try:
        resolved_session, turns = load_session_turns(source, session_id=session)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    analysis = analyze_session(
        turns,
        session_id=resolved_session,
        block_size=block_size,
        ttl_seconds=ttl_seconds,
    )
    if len(turns) < 2 or analysis.analyzed_pairs == 0 or analysis.prefix_reuse_rate is None:
        typer.echo(
            "Insufficient data: need at least 2 comparable turns to evaluate KV-cache gate.",
            err=True,
        )
        raise typer.Exit(code=2)

    simulation = simulate_what_if(
        turns,
        session_id=resolved_session,
        block_size=block_size,
        input_price_per_mtok=input_price,
        ttl_seconds=ttl_seconds,
    )
    console = Console()
    failures: list[str] = []

    if analysis.prefix_reuse_rate < min_prefix_reuse:
        failures.append(
            f"theoretical_prefix_overlap {_fmt_pct(analysis.prefix_reuse_rate)} < "
            f"threshold {_fmt_pct(min_prefix_reuse)}"
        )

    if min_backend_hit_rate is not None:
        if analysis.backend_cache_hit_rate is None:
            failures.append(
                f"backend_cache_hit_rate unavailable: trace lacks backend cache telemetry "
                f"(required >= {_fmt_pct(min_backend_hit_rate)})"
            )
        elif analysis.backend_cache_hit_rate < min_backend_hit_rate:
            failures.append(
                f"backend_cache_hit_rate {_fmt_pct(analysis.backend_cache_hit_rate)} < "
                f"threshold {_fmt_pct(min_backend_hit_rate)}"
            )

    tool_causes = {RootCauseCode.TOOL_ORDER_DRIFT, RootCauseCode.TOOL_SCHEMA_MUTATION}
    tool_drift_turns = [
        rep for rep in analysis.turn_reports if any(c in tool_causes for c in rep.root_causes)
    ]
    if max_tool_drift is not None and len(tool_drift_turns) > max_tool_drift:
        failures.append(f"tool_drift_events {len(tool_drift_turns)} > threshold {max_tool_drift}")

    if fail_on_break:
        ignored = {RootCauseCode.NONE}
        if ignore_compaction:
            ignored.add(RootCauseCode.HISTORY_PREFIX_SHIFT)
        breaking = [
            rep for rep in analysis.turn_reports if any(c not in ignored for c in rep.root_causes)
        ]
        if breaking:
            failures.append(f"cache_breaks {len(breaking)} turn(s) flagged with --fail-on-break")

    passed = not failures
    if github_summary or markdown_out is not None:
        md = render_gate_markdown(
            analysis,
            simulation,
            passed=passed,
            failures=failures,
            min_prefix_reuse=min_prefix_reuse,
            min_backend_hit_rate=min_backend_hit_rate,
            max_tool_drift=max_tool_drift,
        )
        if markdown_out is not None:
            markdown_out.parent.mkdir(parents=True, exist_ok=True)
            markdown_out.write_text(md, encoding="utf-8")
        if github_summary:
            summary_path_str = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary_path_str:
                summary_path = Path(summary_path_str)
                summary_path.parent.mkdir(parents=True, exist_ok=True)
                with summary_path.open("a", encoding="utf-8") as fh:
                    fh.write(md)
                    if not md.endswith("\n"):
                        fh.write("\n")
            else:
                typer.echo(
                    "Warning: --github-summary requested but GITHUB_STEP_SUMMARY is not set.",
                    err=True,
                )

    if analysis.total_evicted_tokens > 0 and not fail_on_break:
        console.print(
            f"[yellow]Warning:[/yellow] {analysis.total_evicted_tokens} backend-evicted token(s) "
            "detected (pass --fail-on-break to fail on evictions)."
        )

    ratios_summary = (
        f"theoretical_prefix_overlap={_fmt_pct(analysis.prefix_reuse_rate)}, "
        f"backend_cache_hit_rate={_fmt_pct(analysis.backend_cache_hit_rate)}"
    )

    if failures:
        console.print(f"[bold red]GATE FAILED[/bold red] ({ratios_summary})")
        for msg in failures:
            console.print(f"  - {_safe_markup(msg)}")
        culprits = [
            rep for rep in analysis.turn_reports if rep.root_causes != (RootCauseCode.NONE,)
        ]
        for rep in culprits:
            codes = ", ".join(c.value for c in rep.root_causes)
            console.print(
                Text(
                    f"  turn #{rep.seq_num}: [{sanitize_terminal_text(codes)}] "
                    f"{sanitize_terminal_text(rep.summary)}"
                )
            )
        raise typer.Exit(code=1)

    console.print(
        f"[bold green]GATE PASSED[/bold green] "
        f"(session={_safe_markup(analysis.session_id)}, "
        f"{ratios_summary}, "
        f"tool_drift={len(tool_drift_turns)})"
    )


@app.command("report")
def report_cmd(
    source: Annotated[Path, typer.Argument(help="SQLite database or JSONL trace file.")],
    output: Annotated[
        Path, typer.Option("-o", "--output", help="Destination path for the HTML X-Ray report.")
    ] = Path("xray.html"),
    session: Annotated[str | None, typer.Option("--session", help="Session ID to export.")] = None,
    block_size: Annotated[
        int, typer.Option("--block-size", help="KV-cache block size in tokens.")
    ] = 16,
    input_price: Annotated[
        float | None,
        typer.Option("--input-price", help="Override input price in USD per 1M tokens."),
    ] = None,
    ttl_seconds: Annotated[
        int | None, typer.Option("--ttl-seconds", help="Override expected cache TTL in seconds.")
    ] = None,
) -> None:
    """Generate a self-contained interactive HTML KV-Block X-Ray report."""
    try:
        target = write_xray_report(
            source,
            output,
            session_id=session,
            block_size=block_size,
            input_price_per_mtok=input_price,
            ttl_seconds=ttl_seconds,
        )
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    size_kb = target.stat().st_size / 1024.0
    Console().print(
        f"[bold green]Report written:[/bold green] {target} ({size_kb:.1f} KiB, 0 external assets)"
    )


@app.command(
    "wrap",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def wrap_cmd(
    ctx: typer.Context,
    upstream: Annotated[
        str,
        typer.Option("--upstream", help="Upstream LLM base URL."),
    ],
    db: Annotated[
        Path,
        typer.Option("--db", help="SQLite WAL database path."),
    ] = Path("session.sqlite"),
    session: Annotated[
        str | None,
        typer.Option("--session", help="Session ID (defaults to UTC timestamped id)."),
    ] = None,
    heal: Annotated[
        bool,
        typer.Option(
            "--heal",
            help=(
                "Opt-in safe normalization "
                "(sort tools, canonicalize schemas, preserve breakpoints)."
            ),
        ),
    ] = False,
    heal_volatile_system: Annotated[
        bool,
        typer.Option(
            "--heal-volatile-system",
            help="Opt-in surgical healer: stabilize volatile header lines inside system prompts.",
        ),
    ] = False,
    pin_cache_key: Annotated[
        str | None,
        typer.Option(
            "--pin-cache-key",
            help="Opt-in surgical healer: pin prompt_cache_key on OpenAI Chat/Responses.",
        ),
    ] = None,
    redact: Annotated[
        bool,
        typer.Option(
            "--redact",
            help="Strip prompt/message/tool plaintext before writing to SQLite or JSONL.",
        ),
    ] = False,
) -> None:
    """Run a command with LLM env vars routed through an ephemeral local KVSeam proxy."""
    command = list(ctx.args)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        typer.echo("Error: Provide a command after '--'.", err=True)
        raise typer.Exit(code=2)

    session_id = session or f"wrap-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
    console = Console()
    captured_count = 0

    def _on_turn(turn: CapturedTurn) -> None:
        nonlocal captured_count
        captured_count += 1
        render_turn_summary(turn, console)

    config = ProxyConfig(
        upstream_url=upstream,
        host="127.0.0.1",
        port=0,
        db_path=db,
        session_id=session_id,
        on_turn_captured=_on_turn,
        heal=heal,
        redact=redact,
        heal_volatile_system=heal_volatile_system,
        pin_cache_key=pin_cache_key,
    )
    try:
        validate_upstream_url(upstream)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    rc = run_wrapped_command(command, config)
    if captured_count > 0:
        console.print(
            f"[dim]Captured {captured_count} turn(s) in {db} (session={session_id}). "
            f"Run:[/dim] kvseam report {db} --session {session_id} -o xray.html"
        )
    if rc != 0:
        raise typer.Exit(code=rc)


@app.command("doctor")
def doctor_cmd(
    upstream: Annotated[
        str,
        typer.Option("--upstream", help="Upstream LLM base URL to probe."),
    ],
    model: Annotated[
        str | None,
        typer.Option("--model", help="Model name to include in the probe."),
    ] = None,
    provider: Annotated[
        str,
        typer.Option("--provider", help="Provider format: auto|ollama|openai|anthropic|gemini."),
    ] = "auto",
    prefix_tokens: Annotated[
        int,
        typer.Option("--prefix-tokens", help="Approximate probe prefix size in words/tokens."),
    ] = 160,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Send a two-turn identical-prefix probe to verify live backend cache telemetry."""
    result = run_doctor_probe(
        upstream,
        model=model,
        provider=provider,
        prefix_tokens=prefix_tokens,
    )
    if as_json:
        typer.echo(json.dumps(result.to_dict(), indent=2))
        if not result.reachable:
            raise typer.Exit(code=1)
        return

    console = Console()
    t2_cached = (
        str(result.turn2_telemetry.cached_tokens)
        if result.turn2_telemetry is not None and result.turn2_telemetry.cached_tokens is not None
        else "-"
    )
    t2_prompt = (
        str(result.turn2_telemetry.prompt_tokens)
        if result.turn2_telemetry is not None and result.turn2_telemetry.prompt_tokens is not None
        else "-"
    )
    t2_load = (
        f"{result.turn2_telemetry.load_duration_ms:.0f}ms"
        if result.turn2_telemetry is not None
        and result.turn2_telemetry.load_duration_ms is not None
        else "-"
    )
    body = (
        f"[bold]Upstream:[/bold]        {result.upstream_url} ({result.provider.value})\n"
        f"[bold]Endpoint/Model:[/bold]  {result.endpoint} / {result.model}\n"
        f"[bold]Reachable:[/bold]       {'yes' if result.reachable else 'no'}\n"
        f"[bold]TTFT T1 -> T2:[/bold]   {_fmt_ms(result.turn1_ttft_ms)} -> "
        f"{_fmt_ms(result.turn2_ttft_ms)} "
        f"({f'{result.ttft_drop_pct:.1f}% drop' if result.ttft_drop_pct is not None else '-'})\n"
        f"[bold]T2 Cache:[/bold]        cached={t2_cached} / prompt={t2_prompt} "
        f"(load_duration={t2_load})\n"
        f"[bold]Telemetry OK:[/bold]    {'yes' if result.cache_telemetry_present else 'no'} | "
        f"[bold]Hit Observed:[/bold] {'yes' if result.cache_hit_observed else 'no'}\n\n"
        + "\n".join(f"• {line}" for line in result.diagnostics)
    )
    border = "green" if result.cache_hit_observed else ("yellow" if result.reachable else "red")
    console.print(Panel(body, title="kvseam doctor", border_style=border))
    if not result.reachable:
        raise typer.Exit(code=1)


def _read_watch_snapshot(db_path: Path, session: str | None) -> tuple[str, list[CapturedTurn]]:
    return read_turns_readonly(db_path, session)


@app.command("watch")
def watch_cmd(
    db_path: Annotated[Path, typer.Argument(help="SQLite WAL session database to watch.")],
    session: Annotated[str | None, typer.Option("--session", help="Session ID to watch.")] = None,
    interval: Annotated[
        float, typer.Option("--interval", help="Polling interval in seconds.")
    ] = 0.5,
    block_size: Annotated[
        int, typer.Option("--block-size", help="KV-cache block size in tokens.")
    ] = 16,
    input_price: Annotated[
        float | None,
        typer.Option("--input-price", help="Override input price in USD per 1M tokens."),
    ] = None,
    ttl_seconds: Annotated[
        int | None, typer.Option("--ttl-seconds", help="Override expected cache TTL in seconds.")
    ] = None,
    once: Annotated[
        bool, typer.Option("--once", help="Render one snapshot and exit immediately.")
    ] = False,
) -> None:
    """Watch a live SQLite WAL session database from a second terminal."""
    console = Console()
    poll_interval = max(0.1, interval)
    try:
        resolved_session, turns = _read_watch_snapshot(db_path, session)
    except (sqlite3.Error, ValueError, OSError) as exc:
        typer.echo(f"Error: Cannot read SQLite database '{db_path}': {exc}", err=True)
        raise typer.Exit(code=1) from exc
    dashboard = render_live_dashboard(
        turns,
        session_id=resolved_session,
        target_label=str(db_path),
        block_size=block_size,
        input_price_per_mtok=input_price,
        ttl_seconds=ttl_seconds,
    )
    if once or not sys.stdout.isatty():
        console.print(dashboard)
        return

    refresh_rate = max(1, min(10, round(1.0 / poll_interval)))
    try:
        with Live(
            dashboard,
            console=console,
            refresh_per_second=refresh_rate,
            screen=False,
        ) as live_ctx:
            while True:
                time.sleep(poll_interval)
                try:
                    resolved_session, turns = _read_watch_snapshot(db_path, session)
                    live_ctx.update(
                        render_live_dashboard(
                            turns,
                            session_id=resolved_session,
                            target_label=str(db_path),
                            block_size=block_size,
                            input_price_per_mtok=input_price,
                            ttl_seconds=ttl_seconds,
                        ),
                        refresh=True,
                    )
                except (sqlite3.Error, ValueError, OSError) as exc:
                    live_ctx.update(
                        Panel(
                            "[yellow]Cannot read SQLite database: "
                            f"{_safe_markup(str(exc))}[/yellow]",
                            title="kvseam watch",
                            border_style="yellow",
                        ),
                        refresh=True,
                    )
    except KeyboardInterrupt:
        return


@app.command("audit-claude")
def audit_claude_cmd(
    path: Annotated[
        Path | None,
        typer.Argument(
            help=(
                "Claude Code transcript file or directory "
                "(defaults to ~/.claude/projects and ~/.config/claude/projects)."
            ),
        ),
    ] = None,
    input_price: Annotated[
        float | None,
        typer.Option("--input-price", help="Override input price in USD per 1M tokens."),
    ] = None,
    top: Annotated[
        int,
        typer.Option("--top", help="Number of highest-token sessions to display."),
    ] = 10,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Audit local Claude Code JSONL transcripts offline (deduplicated, 5 token types)."""
    try:
        report = audit_claude_transcripts(path, input_price_per_mtok=input_price)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(report.to_dict(), indent=2))
        return

    console = Console()
    unpriced_total = report.main.unpriced_turns + report.subagents.unpriced_turns
    unpriced_line = (
        f"\n[yellow]Unpriced Turns:[/yellow]   {unpriced_total} (missing/unknown model)"
        if unpriced_total > 0
        else ""
    )
    summary = (
        f"[bold]Files Scanned:[/bold]    {report.files_scanned}\n"
        f"[bold]Events -> Turns:[/bold]  {report.raw_events_seen} raw -> "
        f"{report.deduplicated_turns} deduplicated\n"
        f"[bold]Pricing As Of:[/bold]    {_safe_markup(report.pricing_as_of)} "
        f"(est. input+cache USD only)\n"
        f"[dim]{_safe_markup(report.methodology)}[/dim]{unpriced_line}"
    )
    console.print(Panel(summary, title="kvseam audit-claude", border_style="cyan"))

    lane_table = Table(title="Lane Breakdown (Main vs Subagents)")
    lane_table.add_column("Lane", style="bold")
    lane_table.add_column("Turns", justify="right")
    lane_table.add_column("Hit Rate", justify="right")
    lane_table.add_column("Input", justify="right")
    lane_table.add_column("Output", justify="right")
    lane_table.add_column("Cache Read", justify="right")
    lane_table.add_column("Write 5m", justify="right")
    lane_table.add_column("Write 1h", justify="right")
    lane_table.add_column("Switches", justify="right")
    lane_table.add_column(">5m Gaps/Drops", justify="right")
    lane_table.add_column("Est. USD", justify="right")
    for label, stats in (("main", report.main), ("subagents", report.subagents)):
        cost_s = (
            f"${stats.est_input_cache_cost_usd:.4f}"
            if stats.est_input_cache_cost_usd is not None
            else "-"
        )
        lane_table.add_row(
            label,
            str(stats.turn_count),
            _fmt_pct(stats.cache_hit_rate),
            str(stats.input_tokens),
            str(stats.output_tokens),
            str(stats.cache_read_tokens),
            str(stats.cache_write_5m_tokens),
            str(stats.cache_write_1h_tokens),
            str(stats.model_switches),
            f"{stats.gaps_over_5m}/{stats.ttl_gap_drops}",
            cost_s,
        )
    console.print(lane_table)

    if report.sessions and top > 0:
        sess_table = Table(title=f"Top {min(top, len(report.sessions))} Sessions")
        sess_table.add_column("Session", overflow="ellipsis", max_width=28)
        sess_table.add_column("Lane")
        sess_table.add_column("Turns", justify="right")
        sess_table.add_column("Hit Rate", justify="right")
        sess_table.add_column("Prompt Tok", justify="right")
        sess_table.add_column("Est. USD", justify="right")
        for sess in report.sessions[:top]:
            cost_s = (
                f"${sess.stats.est_input_cache_cost_usd:.4f}"
                if sess.stats.est_input_cache_cost_usd is not None
                else "-"
            )
            sess_table.add_row(
                Text(sanitize_terminal_text(sess.session_id)),
                Text(sanitize_terminal_text(sess.lane)),
                str(sess.stats.turn_count),
                _fmt_pct(sess.stats.cache_hit_rate),
                str(sess.stats.total_prompt_tokens),
                cost_s,
            )
        console.print(sess_table)


@app.command("demo")
def demo_cmd(
    output: Annotated[
        Path,
        typer.Option("-o", "--output", help="Destination path for the demo HTML X-Ray report."),
    ] = Path("kvseam-demo-xray.html"),
    open_browser: Annotated[
        bool,
        typer.Option("--open", help="Open the generated demo HTML report in your browser."),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Generate the offline 8-turn synthetic X-Ray demo (no API keys or GPU required)."""
    analysis, simulation, target = generate_demo_report(output)
    assert target is not None
    size_kb = target.stat().st_size / 1024.0
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "output_path": str(target),
                    "size_bytes": target.stat().st_size,
                    "analysis": analysis.to_dict(),
                    "simulation": simulation.to_dict(),
                },
                indent=2,
            )
        )
    else:
        console = Console()
        body = (
            f"[bold]Session:[/bold]           {analysis.session_id} ({analysis.turn_count} turns)\n"
            f"[bold]Theoretical Overlap:[/bold] {_fmt_pct(simulation.baseline_prefix_reuse_rate)} "
            f"-> [green]{_fmt_pct(simulation.simulated_prefix_reuse_rate)}[/green] "
            f"(rescued {simulation.tokens_rescued} tok / {simulation.blocks_rescued} blk)\n"
            f"[bold]Wasted / Evicted:[/bold]  {analysis.wasted_recompute_tokens} tok (prefix) | "
            f"{analysis.total_evicted_tokens} tok (backend)\n"
            f"[bold]Report Written:[/bold]    {target} ({size_kb:.1f} KiB, 0 external assets)"
        )
        console.print(Panel(body, title="kvseam demo (synthetic trace)", border_style="cyan"))

        table = Table(title="What-If Per-Fix Impact")
        table.add_column("Fix", style="bold")
        table.add_column("Reuse After", justify="right")
        table.add_column("Tokens Rescued", justify="right")
        table.add_column("Blocks Rescued", justify="right")
        for impact in simulation.fix_impacts:
            table.add_row(
                impact.fix_id,
                _fmt_pct(impact.simulated_prefix_reuse_rate),
                str(impact.tokens_rescued),
                str(impact.blocks_rescued),
            )
        console.print(table)

    if open_browser:
        webbrowser.open(target.resolve().as_uri())
