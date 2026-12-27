"""CLI entrypoint for Toknix."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel

from toknix import __version__
from toknix.models import CapturedTurn
from toknix.proxy import ProxyConfig, create_proxy_app

app = typer.Typer(
    name="toknix",
    help="Local-first debugger for KV-cache / prefix caching and tool-schema drift.",
    no_args_is_help=True,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"toknix {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show Toknix version and exit.",
    ),
) -> None:
    """Toknix CLI entrypoint."""


def render_proxy_banner(config: ProxyConfig, console: Console) -> None:
    """Render a concise startup banner showing proxy endpoints and usage hints."""
    local_base = f"http://{config.host}:{config.port}"
    body = (
        f"[bold]Local Proxy:[/bold]  {local_base}\n"
        f"[bold]Upstream:[/bold]     {config.upstream_url}\n"
        f"[bold]SQLite DB:[/bold]    {config.db_path}\n"
        f"[bold]Session ID:[/bold]   {config.session_id}\n\n"
        f"[dim]Point your client at Toknix:[/dim]\n"
        f"  OPENAI_BASE_URL={local_base}/v1\n"
        f"  ANTHROPIC_BASE_URL={local_base}"
    )
    console.print(Panel(body, title=f"toknix proxy v{__version__}", border_style="cyan"))


def render_turn_summary(turn: CapturedTurn, console: Console) -> None:
    """Print a compact one-line telemetry summary for a captured turn."""
    tel = turn.telemetry
    ttft_str = f"{turn.ttft_ms:.1f}ms" if turn.ttft_ms is not None else "-"
    prompt_str = str(tel.prompt_tokens) if tel.prompt_tokens is not None else "-"
    cached_str = str(tel.cached_tokens) if tel.cached_tokens is not None else "-"
    ratio = tel.cache_hit_ratio
    metric_tag = f"{ratio * 100:.0f}%" if ratio is not None else tel.token_count_mode.value
    mode_tag = "sse" if turn.streamed else "json"
    model_str = turn.model or "-"
    err_suffix = f" [yellow]fail-open({turn.proxy_error})[/yellow]" if turn.proxy_error else ""
    console.print(
        f"[bold]#{turn.seq_num}[/bold] [{turn.status_code}] {turn.provider.value} "
        f"{model_str} ({mode_tag}) ttft={ttft_str} total={turn.total_latency_ms:.1f}ms "
        f"cache={cached_str}/{prompt_str} [{metric_tag}]{err_suffix}"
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
) -> None:
    """Run the fail-open HTTP/SSE capture proxy in front of an LLM upstream."""
    session_id = session or f"sess-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
    console = Console()

    def _on_turn(turn: CapturedTurn) -> None:
        render_turn_summary(turn, console)

    config = ProxyConfig(
        upstream_url=upstream,
        host=host,
        port=port,
        db_path=db,
        session_id=session_id,
        on_turn_captured=_on_turn,
    )
    render_proxy_banner(config, console)
    proxy_app = create_proxy_app(config)
    uvicorn.run(proxy_app, host=host, port=port, log_level="warning")
