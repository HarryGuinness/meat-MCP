"""Tests for the ntfy adapter — payload shape, kind→preset mapping, error handling."""

from __future__ import annotations

import httpx

from meat_mcp.notify.ntfy import NtfyAdapter
from meat_mcp.storage import Event, now_ms


def _event(
    *,
    kind: str = "target_reached",
    value: float | None = 93.0,
    serial: str = "ABCDE1234",
) -> Event:
    return Event(
        probe_serial=serial,
        cook_id=1,
        kind=kind,
        value=value,
        occurred_at_ms=now_ms(),
    )


def _ok_transport(captured: list[httpx.Request]) -> httpx.MockTransport:
    """Build a MockTransport that captures requests and returns 200."""

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"id": "1"})

    return httpx.MockTransport(handler)


async def test_ntfy_posts_json_with_kind_preset() -> None:
    captured: list[httpx.Request] = []
    adapter = NtfyAdapter(topic="secret-topic", server_url="https://ntfy.example")
    adapter._client = httpx.AsyncClient(transport=_ok_transport(captured))
    try:
        await adapter.send(_event(kind="target_reached", value=93.0))
    finally:
        await adapter.aclose()

    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == "https://ntfy.example/"

    import json as _json

    body = _json.loads(request.content)
    assert body["topic"] == "secret-topic"
    assert body["priority"] == 5
    assert sorted(body["tags"]) == sorted(["fire", "meat"])
    assert "Target reached" in body["title"]
    # The probe serial is the truncated last-4 form even in adapter output.
    assert "***1234" in body["message"]


async def test_ntfy_alarm_trip_high_uses_priority_5() -> None:
    captured: list[httpx.Request] = []
    adapter = NtfyAdapter(topic="t", server_url="https://ntfy.example")
    adapter._client = httpx.AsyncClient(transport=_ok_transport(captured))
    try:
        await adapter.send(_event(kind="alarm_trip_high", value=205.0))
    finally:
        await adapter.aclose()

    import json as _json

    body = _json.loads(captured[0].content)
    assert body["priority"] == 5
    assert body["tags"] == ["rotating_light"]


async def test_ntfy_eta_milestone_uses_priority_4() -> None:
    captured: list[httpx.Request] = []
    adapter = NtfyAdapter(topic="t", server_url="https://ntfy.example")
    adapter._client = httpx.AsyncClient(transport=_ok_transport(captured))
    try:
        await adapter.send(_event(kind="eta_milestone", value=30.0))
    finally:
        await adapter.aclose()

    import json as _json

    body = _json.loads(captured[0].content)
    assert body["priority"] == 4
    assert body["tags"] == ["clock"]
    assert "30" in body["title"]


async def test_ntfy_battery_low_uses_priority_3() -> None:
    captured: list[httpx.Request] = []
    adapter = NtfyAdapter(topic="t", server_url="https://ntfy.example")
    adapter._client = httpx.AsyncClient(transport=_ok_transport(captured))
    try:
        await adapter.send(_event(kind="battery_low", value=None))
    finally:
        await adapter.aclose()

    import json as _json

    body = _json.loads(captured[0].content)
    assert body["priority"] == 3
    assert body["tags"] == ["battery"]


async def test_ntfy_unknown_kind_falls_back_to_default() -> None:
    captured: list[httpx.Request] = []
    adapter = NtfyAdapter(topic="t", server_url="https://ntfy.example")
    adapter._client = httpx.AsyncClient(transport=_ok_transport(captured))
    try:
        await adapter.send(_event(kind="some_future_kind", value=None))
    finally:
        await adapter.aclose()

    import json as _json

    body = _json.loads(captured[0].content)
    assert body["priority"] == 3
    assert body["tags"] == ["meat"]


async def test_ntfy_5xx_does_not_raise() -> None:
    """ntfy returning 500 is logged, not propagated, so the dispatcher continues."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    adapter = NtfyAdapter(topic="t", server_url="https://ntfy.example")
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await adapter.send(_event())
    finally:
        await adapter.aclose()


async def test_ntfy_429_does_not_raise() -> None:
    """Rate limit (429) is logged, not raised — dedup keeps retry storms away."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="too many requests")

    adapter = NtfyAdapter(topic="t", server_url="https://ntfy.example")
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await adapter.send(_event())
    finally:
        await adapter.aclose()


async def test_ntfy_timeout_does_not_raise() -> None:
    """Timeout is swallowed; the dispatcher's gather already covers exceptions
    but we'd rather log a structured warning here than let an opaque
    TimeoutException bubble up."""

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("simulated timeout")

    adapter = NtfyAdapter(topic="t", server_url="https://ntfy.example")
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await adapter.send(_event())
    finally:
        await adapter.aclose()


async def test_ntfy_message_includes_value_for_alarm() -> None:
    captured: list[httpx.Request] = []
    adapter = NtfyAdapter(topic="t", server_url="https://ntfy.example")
    adapter._client = httpx.AsyncClient(transport=_ok_transport(captured))
    try:
        await adapter.send(_event(kind="alarm_trip_high", value=205.5))
    finally:
        await adapter.aclose()

    import json as _json

    body = _json.loads(captured[0].content)
    assert "205.5" in body["message"]
