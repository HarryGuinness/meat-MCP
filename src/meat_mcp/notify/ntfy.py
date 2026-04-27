"""ntfy.sh channel adapter.

POSTs JSON to the ntfy server's root endpoint. The topic doubles as the
shared secret on ``ntfy.sh`` (anyone with the topic can subscribe), so it
is treated as sensitive: never logged in cleartext, always passed via
``httpx`` so it shows up in URLs only inside the request layer where the
redaction processor (and the library-logger clamp in
``meat_mcp.logging``) catch it.

The mapping from event ``kind`` to (priority, tags) follows the U5 plan
table — the goal is operator-friendly defaults, not configurability;
users who want different mappings should edit and rebuild for v0.1.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from meat_mcp.storage import Event

_LOG = logging.getLogger(__name__)

DEFAULT_NTFY_SERVER = "https://ntfy.sh"
_HTTP_TIMEOUT_SECONDS = 10.0

# Per-kind (priority, tags) defaults. Anything not listed defaults to
# (3, ["meat"]) — keeps unknown future event kinds visible without a
# silent priority-1 burial.
_KIND_PRESET: dict[str, tuple[int, tuple[str, ...]]] = {
    "target_reached": (5, ("fire", "meat")),
    "alarm_trip_high": (5, ("rotating_light",)),
    "alarm_trip_low": (5, ("rotating_light",)),
    "eta_milestone": (4, ("clock",)),
    "disconnect": (4, ("warning",)),
    "battery_low": (3, ("battery",)),
}


def _last_4(serial: str) -> str:
    """Mirror the ``logging.truncate_serial`` policy for human-facing strings."""
    return "***" + serial[-4:]


def _format_title(event: Event) -> str:
    """Short, kind-specific title shown in the notification banner."""
    if event.kind == "target_reached":
        return "Target reached"
    if event.kind == "alarm_trip_high":
        return "Alarm trip: high"
    if event.kind == "alarm_trip_low":
        return "Alarm trip: low"
    if event.kind == "eta_milestone":
        if event.value is not None:
            return f"{int(event.value)} min to done"
        return "ETA milestone"
    if event.kind == "disconnect":
        return "Probe disconnected"
    if event.kind == "battery_low":
        return "Battery low"
    return f"meat-mcp: {event.kind}"


def _format_message(event: Event) -> str:
    """Body text — includes truncated probe serial + value if meaningful."""
    parts: list[str] = [f"probe {_last_4(event.probe_serial)}"]
    if event.value is not None:
        if event.kind in ("alarm_trip_high", "alarm_trip_low", "target_reached"):
            parts.append(f"{event.value:.1f} °C")
        elif event.kind == "eta_milestone":
            parts.append(f"{int(event.value)} min remaining")
        else:
            parts.append(str(event.value))
    return " — ".join(parts)


@dataclass
class NtfyAdapter:
    """ntfy channel adapter.

    Construct with the server URL and topic; call :meth:`send` with an
    :class:`Event`. Failures (timeout, non-2xx, network error) are logged
    and swallowed — channel-isolation is the dispatcher's contract.
    """

    topic: str
    server_url: str = DEFAULT_NTFY_SERVER
    _client: httpx.AsyncClient | None = field(default=None, init=False, repr=False)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS)
        return self._client

    async def aclose(self) -> None:
        """Close the underlying httpx client. Safe to call multiple times."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _payload(self, event: Event) -> dict[str, Any]:
        priority, tags = _KIND_PRESET.get(event.kind, (3, ("meat",)))
        return {
            "topic": self.topic,
            "title": _format_title(event),
            "message": _format_message(event),
            "priority": priority,
            "tags": list(tags),
        }

    async def send(self, event: Event) -> None:
        """POST one ntfy notification for ``event``.

        Never raises — the dispatcher's ``gather(..., return_exceptions=True)``
        would catch it anyway, but we'd rather log structured outcomes here
        than silently turn them into pickled exception objects.
        """
        client = await self._get_client()
        payload = self._payload(event)
        try:
            response = await client.post(f"{self.server_url}/", json=payload)
        except httpx.TimeoutException:
            _LOG.warning("ntfy POST timed out (kind=%s)", event.kind)
            return
        except httpx.HTTPError as exc:
            _LOG.warning("ntfy POST network error (kind=%s): %s", event.kind, exc)
            return

        if response.status_code >= 400:
            # Log status only — body may include the topic in some server
            # configurations. The redaction processor catches the topic
            # field but not arbitrary substrings inside ``error``.
            _LOG.warning(
                "ntfy POST non-2xx (kind=%s status=%d)",
                event.kind,
                response.status_code,
            )


__all__ = ["DEFAULT_NTFY_SERVER", "NtfyAdapter"]
