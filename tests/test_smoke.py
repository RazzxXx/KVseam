"""Smoke tests for the KVSeam arena."""

from typer.testing import CliRunner

import kvseam
from kvseam.cli.main import app

runner = CliRunner()


def test_import_and_version() -> None:
    assert kvseam.__version__ == "1.0.0"


def test_cli_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert kvseam.__version__ in result.output


def test_cli_help() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "kvseam" in result.output.lower()
