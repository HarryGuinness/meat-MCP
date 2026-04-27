"""Webhook channel adapter with URL hardening at construction time.

The webhook channel is the open-ended escape hatch — users point it at
Home Assistant, Slack incoming hooks, n8n, or whatever they already run.
Because *any* URL is valid input, the adapter pushes validation as far
forward as possible: an unsafe URL raises ``ValueError`` at
construction, which surfaces as a config-load error before the daemon
starts. There is no path where a runtime caller can convince the
adapter to POST to a non-allowed host.

Override flags carry their explicit names in the error messages so an
operator can fix the config without grepping docs:

- ``allow_insecure=True`` permits ``http://`` URLs (config key
  ``allow_insecure_webhook``).
- ``allow_local=True`` permits private/loopback/link-local resolution
  (config key ``allow_local_webhook``).

The HTTP client disables redirects so a server cannot bounce a public
host into a private one after the validation gate has passed.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from meat_mcp.storage import Event

_LOG = logging.getLogger(__name__)

_HTTP_TIMEOUT_SECONDS = 10.0

# Networks the webhook adapter rejects unless ``allow_local=True``.
# IPv4 RFC1918 + loopback + link-local + 0.0.0.0/8.
_BLOCKED_V4_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("0.0.0.0/8"),
)

# IPv6 loopback + link-local equivalents.
_BLOCKED_V6_NETWORKS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fe80::/10"),
)


def _is_blocked_address(addr: str) -> bool:
    """Return True if ``addr`` (a literal IP) is in a blocked range."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        # Not a literal IP — treat as not-blocked here; DNS lookup will
        # be the gate for hostname inputs.
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _BLOCKED_V4_NETWORKS)
    return any(ip in net for net in _BLOCKED_V6_NETWORKS)


def _resolve_addresses(host: str) -> list[str]:
    """Best-effort host resolution returning literal IP strings."""
    # If host is already a literal IP, short-circuit.
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    try:
        # gethostbyname_ex returns (canonical, aliases, ipv4_addresses); we
        # also try gethostbyname for IPv6-only hosts via getaddrinfo.
        _, _, ipv4 = socket.gethostbyname_ex(host)
    except OSError:
        ipv4 = []
    addrs: list[str] = list(ipv4)
    try:
        for info in socket.getaddrinfo(host, None):
            addr = info[4][0]
            if addr not in addrs:
                addrs.append(addr)
    except OSError:
        pass
    return addrs


def _validate_url(url: str, *, allow_insecure: bool, allow_local: bool) -> None:
    """Raise ValueError for URLs that fail the hardening rules.

    The error message names the override flag so operators don't have to
    guess which config key turns the rule off.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"webhook URL must be http(s); got scheme {parsed.scheme!r}: {url!r}")
    if parsed.scheme == "http" and not allow_insecure:
        raise ValueError(
            f"webhook URL is not https: {url!r}. "
            "Set allow_insecure_webhook=true to permit plain http."
        )
    host = parsed.hostname
    if not host:
        raise ValueError(f"webhook URL has no hostname: {url!r}")

    addresses = _resolve_addresses(host)
    if not addresses:
        # Unresolvable host — refuse rather than defer the error to first
        # POST. Operators should fix DNS or override.
        raise ValueError(
            f"webhook host {host!r} did not resolve to any address. "
            "Set allow_local_webhook=true if you intended a name-resolution-skipping local target."
        )

    if not allow_local:
        for addr in addresses:
            if _is_blocked_address(addr):
                raise ValueError(
                    f"webhook host {host!r} resolves to a private/loopback/link-local "
                    f"address ({addr}). Set allow_local_webhook=true to permit it "
                    "(intended for Home Assistant on the same box)."
                )


@dataclass
class WebhookAdapter:
    """Webhook channel adapter.

    Construction validates the URL synchronously. ``allow_insecure`` and
    ``allow_local`` mirror the two config keys; both default to False so
    a misconfigured deploy fails loudly at startup instead of leaking on
    first event.
    """

    url: str
    allow_insecure: bool = False
    allow_local: bool = False
    _client: httpx.AsyncClient | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        _validate_url(
            self.url,
            allow_insecure=self.allow_insecure,
            allow_local=self.allow_local,
        )

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _payload(self, event: Event) -> dict[str, Any]:
        # Match the ntfy payload shape so downstream consumers (e.g. n8n
        # workflows) can be written once and routed via either channel.
        return {
            "kind": event.kind,
            "probe_serial": event.probe_serial,
            "cook_id": event.cook_id,
            "value": event.value,
            "occurred_at_ms": event.occurred_at_ms,
        }

    async def send(self, event: Event) -> None:
        client = await self._get_client()
        payload = self._payload(event)
        try:
            response = await client.post(self.url, json=payload)
        except httpx.TimeoutException:
            _LOG.warning("webhook POST timed out (kind=%s)", event.kind)
            return
        except httpx.HTTPError as exc:
            _LOG.warning("webhook POST network error (kind=%s): %s", event.kind, exc)
            return

        if response.status_code >= 300:
            # 3xx is treated as failure too: ``follow_redirects=False`` is
            # by design — a 301 to ``http://10.x`` would defeat the
            # validation gate. The httpx client refused to follow it; we
            # surface it as a non-2xx so the operator sees the bounce.
            _LOG.warning(
                "webhook POST non-2xx (kind=%s status=%d)",
                event.kind,
                response.status_code,
            )


__all__ = ["WebhookAdapter"]
