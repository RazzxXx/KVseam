"""Minimal CLI stub for Toknix."""

import typer

from toknix import __version__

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
