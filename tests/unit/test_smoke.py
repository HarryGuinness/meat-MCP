"""Smoke tests for the U1 scaffold.

These assert the absolute minimum: the package imports, the CLI is wired,
and every documented subcommand is present. Behavioural tests land with
each unit's implementation.
"""

from __future__ import annotations

from typer.testing import CliRunner

from meat_mcp import __version__
from meat_mcp.cli import app

runner = CliRunner()


def test_package_version_is_string() -> None:
    assert isinstance(__version__, str)
    assert __version__


def test_help_lists_every_subcommand() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    expected = ("daemon", "setup", "mcp", "diagnose", "reset-cook", "rotate-ntfy-topic")
    for subcommand in expected:
        assert subcommand in result.output, f"{subcommand!r} missing from --help output"


def test_version_flag_prints_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0, result.output
    assert __version__ in result.output


def test_subcommands_are_registered() -> None:
    # Now that U7a has implemented every subcommand, smoke-check that
    # ``--help`` resolves for each one (i.e. the registration path works
    # and no top-level import is broken).
    for argv in (
        ["daemon", "--help"],
        ["setup", "--help"],
        ["mcp", "--help"],
        ["diagnose", "--help"],
        ["rotate-ntfy-topic", "--help"],
        ["reset-cook", "--help"],
    ):
        result = runner.invoke(app, argv)
        assert result.exit_code == 0, (argv, result.output)
