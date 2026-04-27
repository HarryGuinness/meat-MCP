"""macOS Notification Center adapter.

On Darwin, prefers ``terminal-notifier`` (Homebrew) for richer
notifications and falls back to the built-in ``osascript`` ``display
notification`` for users who haven't installed it. Off Darwin, the
adapter is a permanent no-op so the dispatcher's fan-out logic doesn't
have to special-case the platform.

Subprocess input is passed as separate ``argv`` entries to
``asyncio.create_subprocess_exec`` — never through a shell — so the
truncated probe serial and human-readable title cannot be (mis)interpreted
as shell metacharacters by a future title format change.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys
from dataclasses import dataclass, field

from meat_mcp.storage import Event

_LOG = logging.getLogger(__name__)


def _last_4(serial: str) -> str:
    return "***" + serial[-4:]


def _format_title(event: Event) -> str:
    if event.kind == "target_reached":
        return "Target reached"
    if event.kind == "alarm_trip_high":
        return "Alarm trip: high"
    if event.kind == "alarm_trip_low":
        return "Alarm trip: low"
    if event.kind == "eta_milestone":
        return "ETA milestone"
    if event.kind == "disconnect":
        return "Probe disconnected"
    if event.kind == "battery_low":
        return "Battery low"
    return f"meat-mcp: {event.kind}"


def _format_message(event: Event) -> str:
    parts = [f"probe {_last_4(event.probe_serial)}"]
    if event.value is not None:
        if event.kind == "eta_milestone":
            parts.append(f"{int(event.value)} min remaining")
        else:
            parts.append(f"{event.value:.1f}")
    return " — ".join(parts)


@dataclass
class MacOSAdapter:
    """macOS Notification Center channel adapter.

    On non-Darwin platforms ``send`` returns immediately. On Darwin the
    adapter discovers ``terminal-notifier`` once at first send (or
    construction) and caches the decision; if neither binary is
    available it logs once and degrades to a no-op for the rest of the
    process's lifetime.
    """

    _resolved: bool = field(default=False, init=False)
    _terminal_notifier_path: str | None = field(default=None, init=False)
    _osascript_path: str | None = field(default=None, init=False)
    _no_op_logged: bool = field(default=False, init=False)

    def _resolve_binaries(self) -> None:
        """Cache the absolute paths of the available notifier binaries."""
        if self._resolved:
            return
        self._terminal_notifier_path = shutil.which("terminal-notifier")
        self._osascript_path = shutil.which("osascript")
        self._resolved = True

    async def send(self, event: Event) -> None:
        if sys.platform != "darwin":
            return

        self._resolve_binaries()
        title = _format_title(event)
        message = _format_message(event)

        if self._terminal_notifier_path is not None:
            await self._run(
                [
                    self._terminal_notifier_path,
                    "-title",
                    title,
                    "-message",
                    message,
                ]
            )
            return

        if self._osascript_path is not None:
            # ``display notification`` AppleScript: title and message are
            # passed as separate quoted strings; we still go through
            # create_subprocess_exec rather than a shell so escaping is
            # the AppleScript engine's problem.
            script = f'display notification "{_escape(message)}" with title "{_escape(title)}"'
            await self._run([self._osascript_path, "-e", script])
            return

        if not self._no_op_logged:
            _LOG.info(
                "macOS adapter: neither terminal-notifier nor osascript "
                "found on PATH; channel disabled for this process"
            )
            self._no_op_logged = True

    async def _run(self, argv: list[str]) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            _LOG.warning("macOS notifier subprocess failed to spawn: %s", exc)
            return
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            _LOG.warning(
                "macOS notifier exited %s (stderr=%r)",
                proc.returncode,
                stderr.decode("utf-8", errors="replace") if stderr else "",
            )


def _escape(text: str) -> str:
    """Escape backslashes and double-quotes for AppleScript string literals."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


__all__ = ["MacOSAdapter"]
