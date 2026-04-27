"""Unit tests for :mod:`meat_mcp.cli`."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from meat_mcp import __version__
from meat_mcp import config as cfg_mod
from meat_mcp.cli import app

runner = CliRunner()


# Help / version -----------------------------------------------------------


def test_help_lists_all_six_subcommands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    for sub in ("daemon", "setup", "mcp", "diagnose", "reset-cook", "rotate-ntfy-topic"):
        assert sub in result.output


def test_version_flag_prints_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


# Setup --no-scan ----------------------------------------------------------


def _invoke_setup_no_scan(
    cfg_dir: Path,
    *,
    install_supervisor: bool = False,
) -> object:
    """Helper: run ``setup --no-scan`` against ``cfg_dir`` without supervisor install."""
    args = ["setup", "--no-scan", "--config-dir", str(cfg_dir)]
    if not install_supervisor:
        args.append("--no-install-supervisor")
    return runner.invoke(app, args)


def test_setup_no_scan_writes_config_files_with_correct_modes(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    result = _invoke_setup_no_scan(cfg_dir)
    assert result.exit_code == 0, result.output
    cp = cfg_dir / "config.toml"
    sp = cfg_dir / "secrets.toml"
    assert cp.exists()
    assert sp.exists()
    assert stat.S_IMODE(cp.stat().st_mode) == 0o600
    assert stat.S_IMODE(sp.stat().st_mode) == 0o600
    assert stat.S_IMODE(cfg_dir.stat().st_mode) == 0o700


def test_setup_no_scan_prints_claude_desktop_snippet_with_valid_json(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    result = _invoke_setup_no_scan(cfg_dir)
    assert result.exit_code == 0, result.output
    # Find the JSON block. It starts with { and ends with the matching }.
    match = re.search(r"\{[\s\S]*?\"meat-mcp\"[\s\S]*?\}\s*\}\s*\}", result.output)
    assert match is not None, f"no JSON block in output:\n{result.output}"
    parsed = json.loads(match.group(0))
    assert parsed["mcpServers"]["meat-mcp"]["command"] == "meat-mcp"
    assert parsed["mcpServers"]["meat-mcp"]["args"] == ["mcp"]


def test_setup_no_scan_prints_claude_code_cli_snippet(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    result = _invoke_setup_no_scan(cfg_dir)
    assert result.exit_code == 0, result.output
    assert "claude mcp add --transport stdio --scope user meat-mcp" in result.output


def test_setup_no_scan_prints_topic_only_on_first_run(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    first = _invoke_setup_no_scan(cfg_dir)
    assert first.exit_code == 0
    # First run prints the topic.
    sp = cfg_dir / "secrets.toml"
    secrets_text = sp.read_text(encoding="utf-8")
    match = re.search(r'topic\s*=\s*"([^"]+)"', secrets_text)
    assert match is not None
    topic_value = match.group(1)
    assert topic_value in first.output

    # Second run should NOT re-echo the topic.
    second = _invoke_setup_no_scan(cfg_dir)
    assert second.exit_code == 0
    assert topic_value not in second.output
    assert "preserved from existing" in second.output


def test_setup_no_scan_topic_is_url_safe_24_chars(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    result = _invoke_setup_no_scan(cfg_dir)
    assert result.exit_code == 0
    _config, secrets = cfg_mod.load(cfg_dir / "config.toml", cfg_dir / "secrets.toml")
    topic = secrets.notifications.ntfy.topic
    assert topic is not None
    assert re.match(r"^[A-Za-z0-9_-]{24,}$", topic), f"bad topic: {topic!r}"
    assert not topic.startswith("meat-")


def test_setup_with_no_probes_discovered_exits_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real (non-``--no-scan``) setup that finds 0 probes should exit non-zero."""
    cfg_dir = tmp_path / "cfg"

    # Patch ``_scan_for_probes`` to immediately return [].
    async def _empty_scan(seconds: float) -> list[object]:
        return []

    monkeypatch.setattr("meat_mcp.cli._scan_for_probes", _empty_scan)
    result = runner.invoke(
        app,
        ["setup", "--config-dir", str(cfg_dir), "--no-install-supervisor", "--scan-seconds", "0"],
    )
    assert result.exit_code != 0
    assert "no probes discovered" in result.output


def test_setup_writes_macos_plist_with_run_at_load_false_when_no_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS-only: when scan finds no probes, RunAtLoad=false is written."""
    if sys.platform != "darwin":
        pytest.skip("macOS-only test")

    cfg_dir = tmp_path / "cfg"

    async def _empty_scan(seconds: float) -> list[object]:
        return []

    # Sandbox the home directory so we don't pollute the user's real
    # ~/Library/LaunchAgents.
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr("meat_mcp.cli._scan_for_probes", _empty_scan)

    result = runner.invoke(
        app,
        ["setup", "--config-dir", str(cfg_dir), "--scan-seconds", "0"],
    )
    # exit code is non-zero (no probes); but the plist still got written.
    plist_path = fake_home / "Library" / "LaunchAgents" / "com.meatmcp.daemon.plist"
    assert plist_path.exists(), f"plist not written: stdout=\n{result.output}"
    contents = plist_path.read_text(encoding="utf-8")
    assert "RunAtLoad" in contents
    # When probes are absent, RunAtLoad should be false.
    assert "<false/>" in contents
    # And the recovery message should mention completing first cook from Terminal.
    assert "Recovery" in result.output or "first cook" in result.output


def test_setup_no_scan_macos_plist_run_at_load_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS-only: ``--no-scan`` always writes RunAtLoad=false."""
    if sys.platform != "darwin":
        pytest.skip("macOS-only test")

    cfg_dir = tmp_path / "cfg"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    result = runner.invoke(app, ["setup", "--no-scan", "--config-dir", str(cfg_dir)])
    assert result.exit_code == 0
    plist_path = fake_home / "Library" / "LaunchAgents" / "com.meatmcp.daemon.plist"
    assert plist_path.exists()
    assert "<false/>" in plist_path.read_text(encoding="utf-8")


# diagnose / reset-cook with no daemon ------------------------------------


def test_diagnose_with_no_daemon_running_exits_nonzero(tmp_path: Path) -> None:
    socket_path = tmp_path / "absent.sock"
    result = runner.invoke(
        app,
        ["diagnose", "--socket", str(socket_path)],
        env={"MEAT_MCP_STARTUP_WAIT_SECONDS": "0.05"},
    )
    assert result.exit_code != 0
    assert "not reachable" in result.output


def test_reset_cook_with_no_daemon_running_exits_nonzero(tmp_path: Path) -> None:
    socket_path = tmp_path / "absent.sock"
    result = runner.invoke(
        app,
        ["reset-cook", "ABCD", "--socket", str(socket_path)],
        env={"MEAT_MCP_STARTUP_WAIT_SECONDS": "0.05"},
    )
    assert result.exit_code != 0
    assert "not reachable" in result.output


# rotate-ntfy-topic -------------------------------------------------------


def test_rotate_ntfy_topic_changes_secrets_file(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cp = cfg_dir / "config.toml"
    sp = cfg_dir / "secrets.toml"
    # First seed via setup --no-scan.
    seed = _invoke_setup_no_scan(cfg_dir)
    assert seed.exit_code == 0
    before_secrets = sp.read_text(encoding="utf-8")

    # Aim the rotate command's SIGHUP at a non-existent socket so it
    # doesn't try to signal a real daemon.
    fake_sock = tmp_path / "nope.sock"
    result = runner.invoke(
        app,
        [
            "rotate-ntfy-topic",
            "--config",
            str(cp),
            "--secrets",
            str(sp),
            "--socket",
            str(fake_sock),
        ],
    )
    assert result.exit_code == 0, result.output
    after_secrets = sp.read_text(encoding="utf-8")
    assert before_secrets != after_secrets
    # Output mentions the new URL.
    assert "ntfy" in result.output


def test_rotate_ntfy_topic_preserves_mode_0600(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cp = cfg_dir / "config.toml"
    sp = cfg_dir / "secrets.toml"
    seed = _invoke_setup_no_scan(cfg_dir)
    assert seed.exit_code == 0
    fake_sock = tmp_path / "nope.sock"
    result = runner.invoke(
        app,
        [
            "rotate-ntfy-topic",
            "--config",
            str(cp),
            "--secrets",
            str(sp),
            "--socket",
            str(fake_sock),
        ],
    )
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(sp.stat().st_mode) == 0o600


# Smoke: imports resolve --------------------------------------------------


def test_daemon_subcommand_help_resolves() -> None:
    result = runner.invoke(app, ["daemon", "--help"])
    assert result.exit_code == 0
    assert "Start the long-running daemon" in result.output


def test_mcp_subcommand_help_resolves() -> None:
    result = runner.invoke(app, ["mcp", "--help"])
    assert result.exit_code == 0
    assert "stdio MCP server" in result.output


def test_setup_subcommand_help_resolves() -> None:
    result = runner.invoke(app, ["setup", "--help"])
    assert result.exit_code == 0
    assert "no-scan" in result.output


def test_diagnose_subcommand_help_resolves() -> None:
    result = runner.invoke(app, ["diagnose", "--help"])
    assert result.exit_code == 0


def test_reset_cook_subcommand_help_resolves() -> None:
    result = runner.invoke(app, ["reset-cook", "--help"])
    assert result.exit_code == 0
    assert "PROBE_SERIAL" in result.output.upper()


def test_rotate_subcommand_help_resolves() -> None:
    result = runner.invoke(app, ["rotate-ntfy-topic", "--help"])
    assert result.exit_code == 0


# Permission-too-wide is surfaced cleanly ---------------------------------


def test_diagnose_loads_no_config(tmp_path: Path) -> None:
    """Diagnose doesn't read config; this just confirms it runs without one."""
    socket_path = tmp_path / "absent.sock"
    result = runner.invoke(
        app,
        ["diagnose", "--socket", str(socket_path)],
        env={"MEAT_MCP_STARTUP_WAIT_SECONDS": "0.05"},
    )
    # Non-zero because daemon isn't reachable; just assert it didn't crash.
    assert result.exit_code != 0
    assert "not reachable" in result.output


def test_rotate_with_too_wide_secrets_refuses(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cp = cfg_dir / "config.toml"
    sp = cfg_dir / "secrets.toml"
    seed = _invoke_setup_no_scan(cfg_dir)
    assert seed.exit_code == 0
    os.chmod(sp, 0o644)  # widen
    fake_sock = tmp_path / "nope.sock"
    result = runner.invoke(
        app,
        [
            "rotate-ntfy-topic",
            "--config",
            str(cp),
            "--secrets",
            str(sp),
            "--socket",
            str(fake_sock),
        ],
    )
    assert result.exit_code != 0
    assert "chmod 600" in result.output
