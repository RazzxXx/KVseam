"""Smoke tests for the Toknix arena."""

from typer.testing import CliRunner

import toknix
from toknix.cli.main import app

runner = CliRunner()


def test_import_and_version() -> None:
    assert toknix.__version__ == "0.1.0-dev"


def test_cli_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert toknix.__version__ in result.output


def test_cli_help() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "toknix" in result.output.lower()
