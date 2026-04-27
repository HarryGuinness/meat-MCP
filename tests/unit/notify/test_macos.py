"""Tests for the macOS adapter — platform gating and binary discovery."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from meat_mcp.notify.macos import MacOSAdapter
from meat_mcp.storage import Event, now_ms


def _event() -> Event:
    return Event(
        probe_serial="ABCDE1234",
        cook_id=1,
        kind="target_reached",
        value=93.0,
        occurred_at_ms=now_ms(),
    )


async def test_macos_adapter_noop_on_non_darwin() -> None:
    """On non-Darwin, send() returns immediately and never spawns subprocesses."""
    adapter = MacOSAdapter()
    with (
        patch("meat_mcp.notify.macos.sys.platform", "linux"),
        patch("meat_mcp.notify.macos.asyncio.create_subprocess_exec") as spawn,
    ):
        await adapter.send(_event())
    spawn.assert_not_called()


async def test_macos_adapter_uses_terminal_notifier_when_present() -> None:
    """On Darwin with terminal-notifier on PATH, that's the binary invoked."""
    adapter = MacOSAdapter()

    fake_proc = AsyncMock()
    fake_proc.returncode = 0
    fake_proc.communicate = AsyncMock(return_value=(b"", b""))

    def which_stub(name: str) -> str | None:
        return f"/opt/homebrew/bin/{name}" if name == "terminal-notifier" else None

    with (
        patch("meat_mcp.notify.macos.sys.platform", "darwin"),
        patch("meat_mcp.notify.macos.shutil.which", side_effect=which_stub),
        patch(
            "meat_mcp.notify.macos.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ) as spawn,
    ):
        await adapter.send(_event())

    spawn.assert_called_once()
    args = spawn.call_args.args
    assert args[0] == "/opt/homebrew/bin/terminal-notifier"
    assert "-title" in args
    assert "-message" in args


async def test_macos_adapter_falls_back_to_osascript() -> None:
    """Without terminal-notifier, osascript is used."""
    adapter = MacOSAdapter()

    fake_proc = AsyncMock()
    fake_proc.returncode = 0
    fake_proc.communicate = AsyncMock(return_value=(b"", b""))

    def which_stub(name: str) -> str | None:
        return "/usr/bin/osascript" if name == "osascript" else None

    with (
        patch("meat_mcp.notify.macos.sys.platform", "darwin"),
        patch("meat_mcp.notify.macos.shutil.which", side_effect=which_stub),
        patch(
            "meat_mcp.notify.macos.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ) as spawn,
    ):
        await adapter.send(_event())

    args = spawn.call_args.args
    assert args[0] == "/usr/bin/osascript"
    assert args[1] == "-e"
    assert "display notification" in args[2]


async def test_macos_adapter_noop_when_neither_binary_present() -> None:
    """When neither binary is on PATH, no subprocess is spawned."""
    adapter = MacOSAdapter()

    with (
        patch("meat_mcp.notify.macos.sys.platform", "darwin"),
        patch("meat_mcp.notify.macos.shutil.which", return_value=None),
        patch("meat_mcp.notify.macos.asyncio.create_subprocess_exec") as spawn,
    ):
        await adapter.send(_event())

    spawn.assert_not_called()


async def test_macos_adapter_caches_negative_lookup() -> None:
    """When neither binary is found, subsequent sends do not re-run shutil.which."""
    adapter = MacOSAdapter()

    with (
        patch("meat_mcp.notify.macos.sys.platform", "darwin"),
        patch("meat_mcp.notify.macos.shutil.which", return_value=None) as which,
        patch("meat_mcp.notify.macos.asyncio.create_subprocess_exec"),
    ):
        await adapter.send(_event())
        await adapter.send(_event())
        await adapter.send(_event())

    # Two lookups (one for terminal-notifier, one for osascript) on the
    # FIRST send, then cached afterwards.
    assert which.call_count == 2


async def test_macos_adapter_passes_args_separately_no_shell() -> None:
    """Confirm we use create_subprocess_exec (per-arg), not shell."""
    adapter = MacOSAdapter()

    fake_proc = AsyncMock()
    fake_proc.returncode = 0
    fake_proc.communicate = AsyncMock(return_value=(b"", b""))

    def which_stub(name: str) -> str | None:
        return f"/opt/homebrew/bin/{name}" if name == "terminal-notifier" else None

    with (
        patch("meat_mcp.notify.macos.sys.platform", "darwin"),
        patch("meat_mcp.notify.macos.shutil.which", side_effect=which_stub),
        patch(
            "meat_mcp.notify.macos.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ) as spawn,
    ):
        await adapter.send(_event())

    # No shell=True kwarg, no string command — first positional arg is the
    # binary, and remaining positional args are the literal argv tokens.
    args = spawn.call_args.args
    kwargs = spawn.call_args.kwargs
    assert "shell" not in kwargs
    # title and message are present as separate positional args, not concatenated.
    assert "-title" in args
    title_index = args.index("-title")
    assert isinstance(args[title_index + 1], str)


async def test_macos_adapter_nonzero_exit_does_not_raise() -> None:
    """If the notifier returns non-zero, we log but do not raise."""
    adapter = MacOSAdapter()

    fake_proc = AsyncMock()
    fake_proc.returncode = 1
    fake_proc.communicate = AsyncMock(return_value=(b"", b"some error"))

    def which_stub(name: str) -> str | None:
        return f"/opt/homebrew/bin/{name}" if name == "terminal-notifier" else None

    with (
        patch("meat_mcp.notify.macos.sys.platform", "darwin"),
        patch("meat_mcp.notify.macos.shutil.which", side_effect=which_stub),
        patch(
            "meat_mcp.notify.macos.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ),
    ):
        await adapter.send(_event())  # Must not raise.
