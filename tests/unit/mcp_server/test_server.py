"""Unit tests for :class:`MeatMCPServer` (the FastMCP tools layer).

These tests inject a stub :class:`DaemonSocketClient`-shaped object via
:meth:`MeatMCPServer.set_client_for_testing`, so each tool can be
exercised without a real Unix socket. Tests cover:

- Each tool's happy path (request shape, response mapping).
- Pre-socket bounds checks on ``set_target`` and ``set_alarms``.
- ``reset_cook`` proceeds without an ``allow_writes`` gate (the daemon
  makes the call; the MCP layer doesn't pre-gate).
- Daemon-down path: stub raises :class:`DaemonUnreachableError`; the
  tool surfaces a :class:`ToolError` with the documented hint.
- ``RemoteError`` mapping preserves the daemon's error code so Claude
  can recognise specific failure modes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from meat_mcp.mcp_server import (
    DAEMON_UNREACHABLE_HINT,
    DaemonTimeoutError,
    DaemonUnreachableError,
    DiagnoseReport,
    MeatMCPServer,
    ProbeInfo,
    ProbeSnapshot,
    RemoteError,
    WriteResult,
)

# Stub client -------------------------------------------------------------


@dataclass
class _StubClient:
    """Records every ``call`` and lets tests script responses per op.

    The shape mirrors :class:`DaemonSocketClient` enough for tool methods
    to behave normally — ``call(op, args)`` is async and returns dicts.
    Tests configure either canned responses or raising side-effects.
    """

    responses: dict[str, Any] = field(default_factory=dict)
    raises: dict[str, Exception] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    call_callback: Callable[[str, dict[str, Any]], dict[str, Any] | None] | None = None
    closed: bool = False

    async def call(self, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((op, dict(args or {})))
        if self.call_callback is not None:
            override = self.call_callback(op, args or {})
            if override is not None:
                return override
        if op in self.raises:
            raise self.raises[op]
        if op in self.responses:
            response = self.responses[op]
            if callable(response):
                return response(args or {})
            return response
        return {}

    async def close(self) -> None:
        self.closed = True


# Helpers -----------------------------------------------------------------


def _server_with_stub(stub: _StubClient) -> MeatMCPServer:
    server = MeatMCPServer()
    server.set_client_for_testing(stub)  # type: ignore[arg-type]
    return server


# list_probes -------------------------------------------------------------


async def test_list_probes_returns_typed_models() -> None:
    stub = _StubClient(
        responses={
            "list_probes": {
                "probes": [
                    {
                        "serial": "ABCD",
                        "connection_state": "connected",
                        "session_id": 7,
                        "cook_id": 12,
                        "last_status_ts_ms": 1_700_000_000_000,
                        "rssi": -60,
                    }
                ]
            }
        }
    )
    server = _server_with_stub(stub)
    probes = await server.list_probes()
    assert len(probes) == 1
    assert isinstance(probes[0], ProbeInfo)
    assert probes[0].serial == "ABCD"
    assert probes[0].connection_state == "connected"
    assert probes[0].session_id == 7
    assert probes[0].rssi == -60
    assert stub.calls == [("list_probes", {})]


async def test_list_probes_empty() -> None:
    stub = _StubClient(responses={"list_probes": {"probes": []}})
    server = _server_with_stub(stub)
    assert await server.list_probes() == []


# get_status --------------------------------------------------------------


async def test_get_status_filtered_by_serial() -> None:
    stub = _StubClient(
        responses={
            "get_status": {
                "serial": "XYZ",
                "connection_state": "connected",
                "session_id": 1,
                "cook_id": 5,
                "last_status_ts_ms": 1_700_000_000_000,
                "rssi": -60,
                "last_sample_age_ms": 800,
            }
        }
    )
    server = _server_with_stub(stub)
    snaps = await server.get_status("XYZ")
    assert len(snaps) == 1
    assert isinstance(snaps[0], ProbeSnapshot)
    assert snaps[0].serial == "XYZ"
    assert snaps[0].last_sample_age_ms == 800
    assert stub.calls == [("get_status", {"probe_serial": "XYZ"})]


async def test_get_status_broadcast_lists_then_per_probe() -> None:
    """When probe_serial is None, broadcast: list then per-probe get_status.

    Mirrors the daemon's two-op pattern so each snapshot carries its
    derived ``last_sample_age_ms``.
    """
    list_payload = {
        "probes": [
            {"serial": "AAA", "connection_state": "connected"},
            {"serial": "BBB", "connection_state": "advertisement_only"},
        ]
    }

    def respond(op: str, args: dict[str, Any]) -> dict[str, Any] | None:
        if op == "list_probes":
            return list_payload
        if op == "get_status":
            return {
                "serial": args["probe_serial"],
                "connection_state": "connected",
                "last_sample_age_ms": 100,
            }
        return None

    stub = _StubClient(call_callback=respond)
    server = _server_with_stub(stub)
    snaps = await server.get_status(None)
    assert {s.serial for s in snaps} == {"AAA", "BBB"}
    # First call must be list_probes; subsequent ones get_status.
    assert stub.calls[0] == ("list_probes", {})
    assert {c[1]["probe_serial"] for c in stub.calls[1:]} == {"AAA", "BBB"}


async def test_get_status_unknown_probe_remote_error_surfaces() -> None:
    stub = _StubClient(raises={"get_status": RemoteError("unknown_probe", "no probe named NOPE")})
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.get_status("NOPE")
    assert "unknown_probe" in str(exc_info.value)


# set_target --------------------------------------------------------------


async def test_set_target_passes_args_and_returns_write_result() -> None:
    stub = _StubClient(responses={"set_target": {}})
    server = _server_with_stub(stub)
    result = await server.set_target("ABCD", 93.0)
    assert isinstance(result, WriteResult)
    assert result.ok is True
    assert result.probe_serial == "ABCD"
    assert result.op == "set_target"
    assert stub.calls == [("set_target", {"probe_serial": "ABCD", "temp_c": 93.0})]


async def test_set_target_min_bound_inclusive() -> None:
    stub = _StubClient(responses={"set_target": {}})
    server = _server_with_stub(stub)
    await server.set_target("ABCD", 0.0)  # exactly the min — allowed.
    assert stub.calls[-1][1]["temp_c"] == 0.0


async def test_set_target_max_bound_inclusive() -> None:
    stub = _StubClient(responses={"set_target": {}})
    server = _server_with_stub(stub)
    await server.set_target("ABCD", 110.0)  # exactly the max — allowed.
    assert stub.calls[-1][1]["temp_c"] == 110.0


async def test_set_target_rejects_below_min_pre_socket() -> None:
    stub = _StubClient(responses={"set_target": {}})
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.set_target("ABCD", -0.1)
    assert "out_of_range" in str(exc_info.value)
    # Critical: the call was NEVER routed to the socket.
    assert stub.calls == []


async def test_set_target_rejects_above_max_pre_socket() -> None:
    stub = _StubClient(responses={"set_target": {}})
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.set_target("ABCD", 110.1)
    assert "out_of_range" in str(exc_info.value)
    assert stub.calls == []


async def test_set_target_remote_write_disabled_propagates() -> None:
    """When the daemon refuses (allow_writes=False), the tool surfaces ``write_disabled``."""
    stub = _StubClient(
        raises={"set_target": RemoteError("write_disabled", "allow_writes is disabled")}
    )
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.set_target("ABCD", 50.0)
    assert "write_disabled" in str(exc_info.value)
    # Bounds check passed; the call did go to the socket.
    assert stub.calls[0][0] == "set_target"


# set_alarms --------------------------------------------------------------


async def test_set_alarms_passes_both_bounds() -> None:
    stub = _StubClient(responses={"set_alarms": {}})
    server = _server_with_stub(stub)
    result = await server.set_alarms("ABCD", low_c=10.0, high_c=200.0)
    assert isinstance(result, WriteResult)
    assert stub.calls == [("set_alarms", {"probe_serial": "ABCD", "low_c": 10.0, "high_c": 200.0})]


async def test_set_alarms_low_only() -> None:
    stub = _StubClient(responses={"set_alarms": {}})
    server = _server_with_stub(stub)
    await server.set_alarms("ABCD", low_c=5.0, high_c=None)
    # high_c omitted from args.
    assert stub.calls[-1][1] == {"probe_serial": "ABCD", "low_c": 5.0}


async def test_set_alarms_high_only() -> None:
    stub = _StubClient(responses={"set_alarms": {}})
    server = _server_with_stub(stub)
    await server.set_alarms("ABCD", low_c=None, high_c=80.0)
    assert stub.calls[-1][1] == {"probe_serial": "ABCD", "high_c": 80.0}


async def test_set_alarms_rejects_low_below_min_pre_socket() -> None:
    stub = _StubClient(responses={"set_alarms": {}})
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.set_alarms("ABCD", low_c=-25.0, high_c=None)
    assert "out_of_range" in str(exc_info.value)
    assert "low_c" in str(exc_info.value)
    assert stub.calls == []


async def test_set_alarms_rejects_high_above_max_pre_socket() -> None:
    stub = _StubClient(responses={"set_alarms": {}})
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.set_alarms("ABCD", low_c=None, high_c=251.0)
    assert "out_of_range" in str(exc_info.value)
    assert "high_c" in str(exc_info.value)
    assert stub.calls == []


async def test_set_alarms_low_at_min_inclusive() -> None:
    stub = _StubClient(responses={"set_alarms": {}})
    server = _server_with_stub(stub)
    await server.set_alarms("ABCD", low_c=-20.0, high_c=250.0)
    # Both bounds at the inclusive limits — allowed, hits the socket.
    assert stub.calls[0][0] == "set_alarms"


# reset_cook --------------------------------------------------------------


async def test_reset_cook_proceeds_without_allow_writes_gate() -> None:
    """The MCP layer does not pre-gate ``reset_cook`` — daemon decides."""
    stub = _StubClient(responses={"reset_cook": {}})
    server = _server_with_stub(stub)
    result = await server.reset_cook("ABCD")
    assert isinstance(result, WriteResult)
    assert result.op == "reset_cook"
    # The tool always reaches the socket — there is no pre-gate.
    assert stub.calls == [("reset_cook", {"probe_serial": "ABCD"})]


async def test_reset_cook_remote_unknown_probe_propagates() -> None:
    stub = _StubClient(raises={"reset_cook": RemoteError("unknown_probe", "no probe NOPE")})
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.reset_cook("NOPE")
    assert "unknown_probe" in str(exc_info.value)


# diagnose ----------------------------------------------------------------


async def test_diagnose_returns_typed_report() -> None:
    stub = _StubClient(
        responses={
            "diagnose": {
                "uptime_ms": 12_345,
                "probes": 2,
                "open_cooks": 1,
                "samples": 100,
                "events": 10,
                "queue_depth": 5,
                "persistence_error_count": 0,
                "last_sample_age_ms": 200,
                "ignored_reload_fields": [],
            }
        }
    )
    server = _server_with_stub(stub)
    report = await server.diagnose()
    assert isinstance(report, DiagnoseReport)
    assert report.uptime_ms == 12_345
    assert report.probes == 2
    assert report.queue_depth == 5
    assert "ignored_reload_fields" in report.extra


async def test_diagnose_handles_partial_payload() -> None:
    """Future daemon may add fields; old ones missing should still work."""
    stub = _StubClient(responses={"diagnose": {"uptime_ms": 1, "probes": 0}})
    server = _server_with_stub(stub)
    report = await server.diagnose()
    assert report.uptime_ms == 1
    assert report.probes == 0
    assert report.events == 0  # default
    assert report.queue_depth is None


# Daemon-down + error mapping ---------------------------------------------


async def test_daemon_unreachable_surfaces_with_hint() -> None:
    """The hint to run ``meat-mcp daemon`` is in the surfaced message."""
    from pathlib import Path

    stub = _StubClient(
        raises={
            "list_probes": DaemonUnreachableError(
                Path("/tmp/missing.sock"),
                elapsed_seconds=10.0,
                reason="socket not found",
            )
        }
    )
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.list_probes()
    msg = str(exc_info.value)
    assert "daemon_unreachable" in msg
    assert DAEMON_UNREACHABLE_HINT in msg


async def test_remote_error_preserves_code_in_tool_message() -> None:
    """The daemon's error code is preserved verbatim."""
    stub = _StubClient(raises={"list_probes": RemoteError("rate_limited", "100 req/s exceeded")})
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.list_probes()
    assert "rate_limited" in str(exc_info.value)
    assert "100 req/s" in str(exc_info.value)


async def test_daemon_timeout_surfaces_as_structured_tool_error() -> None:
    stub = _StubClient(
        raises={
            "set_target": DaemonTimeoutError("set_target", 15.0),
        }
    )
    server = _server_with_stub(stub)
    with pytest.raises(ToolError) as exc_info:
        await server.set_target("ABCD", 50.0)
    assert "daemon_timeout" in str(exc_info.value)


async def test_no_client_wired_surfaces_internal_error() -> None:
    """If somehow the lifespan didn't wire a client, we surface a structured error."""
    server = MeatMCPServer()
    # Don't call set_client_for_testing — server has no client.
    with pytest.raises(ToolError) as exc_info:
        await server.list_probes()
    assert "internal_error" in str(exc_info.value)
    assert DAEMON_UNREACHABLE_HINT in str(exc_info.value)


# Tool registration smoke tests ------------------------------------------


async def test_tools_are_registered_on_fastmcp() -> None:
    """All six tools should land on the FastMCP instance with auto-derived schemas."""
    server = MeatMCPServer()
    tools = await server.mcp.list_tools()
    names = {t.name for t in tools}
    assert names == {
        "list_probes",
        "get_status",
        "set_target",
        "set_alarms",
        "reset_cook",
        "diagnose",
    }


async def test_set_target_tool_schema_has_temp_c() -> None:
    """JSON Schema (auto-generated by FastMCP) carries the typed args."""
    server = MeatMCPServer()
    tools = await server.mcp.list_tools()
    set_target = next(t for t in tools if t.name == "set_target")
    props = set_target.inputSchema.get("properties", {})
    assert "probe_serial" in props
    assert "temp_c" in props
    assert props["temp_c"]["type"] == "number"


async def test_set_alarms_tool_schema_has_optional_bounds() -> None:
    server = MeatMCPServer()
    tools = await server.mcp.list_tools()
    set_alarms = next(t for t in tools if t.name == "set_alarms")
    props = set_alarms.inputSchema.get("properties", {})
    assert {"probe_serial", "low_c", "high_c"}.issubset(props.keys())


async def test_lifespan_constructs_unconnected_client() -> None:
    """Lifespan must NOT block on connect — daemon may be down at startup."""
    constructed: list[Any] = []

    class _NoConnectClient:
        def __init__(self) -> None:
            constructed.append(self)
            self.connected = False
            self.closed = False

        async def call(self, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
            self.connected = True
            return {}

        async def close(self) -> None:
            self.closed = True

    server = MeatMCPServer(client_factory=_NoConnectClient)
    # Run the lifespan as a context manager — we should be able to enter
    # and exit without ever calling ``call`` on the client.
    async with server.mcp.settings.lifespan(server.mcp):  # type: ignore[arg-type, misc]
        pass
    assert len(constructed) == 1
    client = constructed[0]
    assert client.connected is False  # never connected
    assert client.closed is True  # closed by lifespan exit
