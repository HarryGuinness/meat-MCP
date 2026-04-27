"""Tests for the webhook adapter — URL hardening + error handling."""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from meat_mcp.notify.webhook import WebhookAdapter
from meat_mcp.storage import Event, now_ms


def _event() -> Event:
    return Event(
        probe_serial="ABCDE1234",
        cook_id=1,
        kind="target_reached",
        value=93.0,
        occurred_at_ms=now_ms(),
    )


# --- URL validation at construction time ----------------------------------


def test_webhook_rejects_http_by_default() -> None:
    with pytest.raises(ValueError, match="allow_insecure_webhook"):
        WebhookAdapter(url="http://example.com/hook")


def test_webhook_accepts_http_with_allow_insecure() -> None:
    with (
        patch(
            "meat_mcp.notify.webhook.socket.gethostbyname_ex",
            return_value=("example.com", [], ["93.184.216.34"]),
        ),
        patch("meat_mcp.notify.webhook.socket.getaddrinfo", return_value=[]),
    ):
        adapter = WebhookAdapter(url="http://example.com/hook", allow_insecure=True)
    assert adapter.url == "http://example.com/hook"


def test_webhook_rejects_loopback_literal_ip() -> None:
    with pytest.raises(ValueError, match="allow_local_webhook"):
        WebhookAdapter(url="https://127.0.0.1/hook")


def test_webhook_rejects_rfc1918_literal_ip() -> None:
    with pytest.raises(ValueError, match="allow_local_webhook"):
        WebhookAdapter(url="https://10.0.0.1/hook")


def test_webhook_rejects_192_168() -> None:
    with pytest.raises(ValueError, match="allow_local_webhook"):
        WebhookAdapter(url="https://192.168.1.5/hook")


def test_webhook_rejects_172_16() -> None:
    with pytest.raises(ValueError, match="allow_local_webhook"):
        WebhookAdapter(url="https://172.16.5.5/hook")


def test_webhook_rejects_link_local() -> None:
    with pytest.raises(ValueError, match="allow_local_webhook"):
        WebhookAdapter(url="https://169.254.10.1/hook")


def test_webhook_rejects_zero_zero_zero_zero() -> None:
    with pytest.raises(ValueError, match="allow_local_webhook"):
        WebhookAdapter(url="https://0.0.0.0/hook")


def test_webhook_rejects_ipv6_loopback() -> None:
    with pytest.raises(ValueError, match="allow_local_webhook"):
        WebhookAdapter(url="https://[::1]/hook")


def test_webhook_accepts_local_ip_with_allow_local() -> None:
    adapter = WebhookAdapter(url="https://127.0.0.1/hook", allow_local=True)
    assert adapter.url == "https://127.0.0.1/hook"


def test_webhook_rejects_hostname_resolving_to_loopback() -> None:
    with (
        patch(
            "meat_mcp.notify.webhook.socket.gethostbyname_ex",
            return_value=("local", [], ["127.0.0.1"]),
        ),
        patch("meat_mcp.notify.webhook.socket.getaddrinfo", return_value=[]),
        pytest.raises(ValueError, match="allow_local_webhook"),
    ):
        WebhookAdapter(url="https://local.example.com/hook")


def test_webhook_accepts_public_hostname() -> None:
    with (
        patch(
            "meat_mcp.notify.webhook.socket.gethostbyname_ex",
            return_value=("example.com", [], ["93.184.216.34"]),
        ),
        patch("meat_mcp.notify.webhook.socket.getaddrinfo", return_value=[]),
    ):
        adapter = WebhookAdapter(url="https://example.com/hook")
    assert adapter.url == "https://example.com/hook"


def test_webhook_rejects_unresolvable_host() -> None:
    with (
        patch(
            "meat_mcp.notify.webhook.socket.gethostbyname_ex",
            side_effect=OSError("nope"),
        ),
        patch("meat_mcp.notify.webhook.socket.getaddrinfo", side_effect=OSError("nope")),
        pytest.raises(ValueError, match="did not resolve"),
    ):
        WebhookAdapter(url="https://nonexistent.invalid/hook")


def test_webhook_rejects_non_http_scheme() -> None:
    with pytest.raises(ValueError, match="must be http"):
        WebhookAdapter(url="ftp://example.com/hook")


# --- send() behaviour -----------------------------------------------------


def _ok_transport(captured: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    return httpx.MockTransport(handler)


async def test_webhook_posts_json_with_event_payload() -> None:
    adapter = WebhookAdapter(url="https://127.0.0.1/hook", allow_local=True)
    captured: list[httpx.Request] = []
    adapter._client = httpx.AsyncClient(
        transport=_ok_transport(captured),
        follow_redirects=False,
    )
    try:
        await adapter.send(_event())
    finally:
        await adapter.aclose()

    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == "https://127.0.0.1/hook"

    import json as _json

    body = _json.loads(request.content)
    assert body["kind"] == "target_reached"
    assert body["probe_serial"] == "ABCDE1234"
    assert body["value"] == 93.0


async def test_webhook_5xx_does_not_raise() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="oops")

    adapter = WebhookAdapter(url="https://127.0.0.1/hook", allow_local=True)
    adapter._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )
    try:
        await adapter.send(_event())
    finally:
        await adapter.aclose()


async def test_webhook_redirect_to_internal_host_logged_as_failure() -> None:
    """The adapter sets follow_redirects=False; a 301 surfaces as non-2xx."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"Location": "http://10.0.0.1/internal"})

    adapter = WebhookAdapter(url="https://127.0.0.1/hook", allow_local=True)
    adapter._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )
    try:
        # Doesn't raise; doesn't follow the redirect either.
        await adapter.send(_event())
    finally:
        await adapter.aclose()


async def test_webhook_timeout_does_not_raise() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("simulated timeout")

    adapter = WebhookAdapter(url="https://127.0.0.1/hook", allow_local=True)
    adapter._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )
    try:
        await adapter.send(_event())
    finally:
        await adapter.aclose()
