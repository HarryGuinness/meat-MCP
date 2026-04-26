"""Typer CLI for meat-mcp.

Subcommands are stubbed in this scaffold and implemented in later units (see
`docs/plans/2026-04-26-001-feat-meat-mcp-v01-monitor-plan.md`):

- `daemon` (U4 / U5 / U9): start the long-running daemon.
- `setup` (U7): pair probes, write config, print MCP client snippets.
- `mcp` (U6): start the stdio MCP server spawned by Claude clients.
- `diagnose` (U7): query daemon health.
- `reset-cook` (U7): force-close + reopen the cook segmenter for a probe.
- `rotate-ntfy-topic` (U7): regenerate the ntfy bearer topic.
"""

from __future__ import annotations

import sys
from typing import NoReturn

import typer

from meat_mcp import __version__

app = typer.Typer(
    name="meat-mcp",
    help="Live monitor + MCP server for the Combustion Predictive Thermometer.",
    no_args_is_help=True,
    add_completion=False,
)


def _not_yet_implemented(subcommand: str) -> NoReturn:
    typer.echo(f"meat-mcp {subcommand}: not yet implemented in this build", err=True)
    raise typer.Exit(code=2)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"meat-mcp {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the installed meat-mcp version and exit.",
    ),
) -> None:
    """Live monitor + MCP server for the Combustion Predictive Thermometer."""


@app.command()
def daemon() -> None:
    """Start the long-running daemon (BLE + persistence + notifications)."""
    _not_yet_implemented("daemon")


@app.command()
def setup() -> None:
    """Discover probes, write config, print MCP client snippets."""
    _not_yet_implemented("setup")


@app.command()
def mcp() -> None:
    """Start the stdio MCP server (spawned by Claude Desktop / Claude Code)."""
    _not_yet_implemented("mcp")


@app.command()
def diagnose() -> None:
    """Report daemon health: uptime, probe count, queue depth, last sample age."""
    _not_yet_implemented("diagnose")


@app.command(name="reset-cook")
def reset_cook(
    probe_id: str = typer.Argument(..., help="Probe serial to reset."),
) -> None:
    """Force-close + reopen the cook segmenter for a probe."""
    _not_yet_implemented(f"reset-cook {probe_id}")


@app.command(name="rotate-ntfy-topic")
def rotate_ntfy_topic() -> None:
    """Regenerate the ntfy bearer topic and reload the daemon."""
    _not_yet_implemented("rotate-ntfy-topic")


def main() -> None:  # pragma: no cover - thin shim
    sys.exit(app())


if __name__ == "__main__":  # pragma: no cover
    main()
