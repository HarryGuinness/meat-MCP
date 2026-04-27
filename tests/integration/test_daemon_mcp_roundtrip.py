"""Daemon ↔ MCP roundtrip integration tests.

These tests stand up the full stack on one process — real
:class:`Repository`, real :class:`Daemon`, real :class:`SocketServer`
listening on a Unix socket, real :class:`DaemonSocketClient` connecting
to it — and exercise each MCP tool end-to-end. The daemon does NOT
spin up real BLE; we seed it with a fake supervisor + snapshot so the
in-process API surface answers as it would in production.

What this test catches that the unit tests can't:

- JSON-line framing across a real socket (the unit stubs hand-roll the
  same protocol but they live in the same module — wire-level
  consistency between client and server is checked here).
- The ``request_id`` propagation contract: bound on the client side
  before send, used by the server side as a structlog contextvar.
- The pre-socket bounds checks DO get enforced even when there's a real
  daemon at the other end (regression guard against accidentally
  routing the validation through a code path that bypasses the check).
- The ``allow_writes=False`` gate at the daemon surfaces as
  ``write_disabled`` to the MCP tool.
"""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import structlog
from mcp.server.fastmcp.exceptions import ToolError

from meat_mcp.daemon import (
    Daemon,
    DaemonConfig,
    NullDispatcher,
    SocketServer,
)
from meat_mcp.daemon.service import ProbeSnapshot
from meat_mcp.mcp_server import (
    DaemonSocketClient,
    MeatMCPServer,
)
from meat_mcp.storage import Repository


def _short_socket_path() -> Path:
    """Short Unix socket path under macOS's 104-byte sun_path limit."""
    base = Path(tempfile.mkdtemp(prefix="mmcp", dir="/tmp"))
    return base / "d.sock"


# Stub supervisor: implements just the surface the daemon's write paths
# touch. Mirrors the pattern in tests/unit/daemon/test_service.py.


@dataclass
class _StubSupervisor:
    probe_serial: str
    is_connected: bool = True
    writes: list[bytes] = field(default_factory=list)

    async def write_uart(self, frame: bytes) -> None:
        self.writes.append(frame)


# Fixtures ----------------------------------------------------------------


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[Repository]:
    db = await Repository.open(tmp_path / "meat.db")
    try:
        yield db
    finally:
        await db.close()


@dataclass
class _Stack:
    """One-shot fixture container holding the running daemon + socket + client."""

    repo: Repository
    daemon: Daemon
    server: SocketServer
    client: DaemonSocketClient
    mcp_server: MeatMCPServer
    socket_path: Path
    supervisor: _StubSupervisor


async def _build_stack(
    repo: Repository,
    *,
    allow_writes: bool = True,
    seed_serial: str = "ABCD",
) -> _Stack:
    """Wire up daemon, socket server, client, MCP server, all backed by ``repo``."""
    cfg = DaemonConfig(allow_writes=allow_writes)
    daemon = Daemon(repository=repo, config=cfg, dispatcher=NullDispatcher())
    # Manually populate the in-memory state the read tools serve from.
    sup = _StubSupervisor(probe_serial=seed_serial)
    daemon._supervisors[seed_serial] = sup  # type: ignore[assignment]
    daemon.snapshots[seed_serial] = ProbeSnapshot(
        serial=seed_serial,
        connection_state="connected",
        session_id=42,
        cook_id=None,
        last_status_ts_ms=1_700_000_000_000,
        rssi=-55,
    )
    # Mark as started so diagnose_stats returns a non-zero uptime.
    daemon._started_at_ms = 1_700_000_000_000  # type: ignore[assignment]

    socket_path = _short_socket_path()
    server = SocketServer(daemon=daemon, repository=repo, socket_path=socket_path)
    await server.start()

    client = DaemonSocketClient(socket_path, startup_wait_seconds=2.0)
    mcp_server = MeatMCPServer()
    mcp_server.set_client_for_testing(client)

    return _Stack(
        repo=repo,
        daemon=daemon,
        server=server,
        client=client,
        mcp_server=mcp_server,
        socket_path=socket_path,
        supervisor=sup,
    )


async def _teardown(stack: _Stack) -> None:
    await stack.client.close()
    await stack.server.stop()
    with contextlib.suppress(OSError):
        stack.socket_path.parent.rmdir()


# Tests -------------------------------------------------------------------


async def test_list_probes_roundtrips_seeded_snapshot(repo: Repository) -> None:
    stack = await _build_stack(repo, seed_serial="XYZ1")
    try:
        probes = await stack.mcp_server.list_probes()
        assert len(probes) == 1
        assert probes[0].serial == "XYZ1"
        assert probes[0].connection_state == "connected"
        assert probes[0].session_id == 42
    finally:
        await _teardown(stack)


async def test_get_status_filtered_returns_seeded_snapshot(repo: Repository) -> None:
    stack = await _build_stack(repo, seed_serial="ABCD")
    try:
        snaps = await stack.mcp_server.get_status("ABCD")
        assert len(snaps) == 1
        assert snaps[0].serial == "ABCD"
        assert snaps[0].rssi == -55
        # Daemon's get_status injects last_sample_age_ms; should be a non-negative int.
        assert snaps[0].last_sample_age_ms is not None
        assert snaps[0].last_sample_age_ms >= 0
    finally:
        await _teardown(stack)


async def test_get_status_broadcast_returns_each_probe(repo: Repository) -> None:
    stack = await _build_stack(repo, seed_serial="A001")
    try:
        # Add a second snapshot directly so list_probes returns 2.
        stack.daemon.snapshots["B002"] = ProbeSnapshot(
            serial="B002",
            connection_state="advertisement_only",
            last_status_ts_ms=1_700_000_000_500,
        )
        # _supervisors stays as one — but get_status reads from snapshots.
        snaps = await stack.mcp_server.get_status(None)
        assert {s.serial for s in snaps} == {"A001", "B002"}
    finally:
        await _teardown(stack)


async def test_get_status_unknown_probe_surfaces_remote_error(repo: Repository) -> None:
    stack = await _build_stack(repo)
    try:
        with pytest.raises(ToolError) as exc_info:
            await stack.mcp_server.get_status("NOPE")
        # The daemon's RPC layer mapped ProbeUnknownError → unknown_probe.
        assert "unknown_probe" in str(exc_info.value)
    finally:
        await _teardown(stack)


async def test_set_target_succeeds_when_allow_writes_true(repo: Repository) -> None:
    stack = await _build_stack(repo, allow_writes=True, seed_serial="ABCD")
    try:
        result = await stack.mcp_server.set_target("ABCD", 93.0)
        assert result.ok is True
        # The daemon's encoder should have written one UART frame.
        assert len(stack.supervisor.writes) == 1
        assert stack.supervisor.writes[0][:2] == b"\xca\xfe"  # sync bytes
    finally:
        await _teardown(stack)


async def test_set_target_write_disabled_when_allow_writes_false(repo: Repository) -> None:
    stack = await _build_stack(repo, allow_writes=False, seed_serial="ABCD")
    try:
        with pytest.raises(ToolError) as exc_info:
            await stack.mcp_server.set_target("ABCD", 93.0)
        assert "write_disabled" in str(exc_info.value)
        # The radio was never written to.
        assert stack.supervisor.writes == []
    finally:
        await _teardown(stack)


async def test_set_target_pre_socket_bounds_check_blocks_before_socket(
    repo: Repository,
) -> None:
    """Out-of-range temp must NOT reach the daemon, even with a real socket."""
    stack = await _build_stack(repo, allow_writes=True, seed_serial="ABCD")
    try:
        with pytest.raises(ToolError) as exc_info:
            # 500 °C is well past the [0, 110] window.
            await stack.mcp_server.set_target("ABCD", 500.0)
        assert "out_of_range" in str(exc_info.value)
        # Sanity: the daemon never saw the call (no UART write).
        assert stack.supervisor.writes == []
    finally:
        await _teardown(stack)


async def test_set_alarms_round_trips(repo: Repository) -> None:
    stack = await _build_stack(repo, allow_writes=True, seed_serial="ABCD")
    try:
        result = await stack.mcp_server.set_alarms("ABCD", low_c=10.0, high_c=200.0)
        assert result.ok is True
        # The daemon's set_alarms emits one UART frame.
        assert len(stack.supervisor.writes) == 1
    finally:
        await _teardown(stack)


async def test_reset_cook_round_trips(repo: Repository) -> None:
    stack = await _build_stack(repo, allow_writes=True, seed_serial="ABCD")
    try:
        # Daemon's reset_cook requires a running segmenter — it raises
        # DaemonError when not started. Start the segmenter only.
        from meat_mcp.daemon.cook_segmenter import CookSegmenter

        async def _open_cook(probe_serial: str, ts_ms: int) -> int:
            return 1

        async def _close_cook(cook_id: int, ts_ms: int) -> None:
            return None

        stack.daemon._segmenter = CookSegmenter(  # type: ignore[assignment]
            open_cook=_open_cook,
            close_cook=_close_cook,
            now_ms_fn=stack.daemon.now_ms_fn,
        )
        result = await stack.mcp_server.reset_cook("ABCD")
        assert result.ok is True
    finally:
        await _teardown(stack)


async def test_diagnose_round_trips(repo: Repository) -> None:
    stack = await _build_stack(repo)
    try:
        report = await stack.mcp_server.diagnose()
        # uptime_ms is computed from started_at_ms; should be non-negative.
        assert report.uptime_ms >= 0
        # ``probes`` here reflects the SQLite probe count (the daemon's
        # diagnose merges supervisor count + repo stats, with repo
        # winning on the ``probes`` key). We didn't insert any rows so
        # the count is 0 even though we have a supervisor in memory.
        assert report.probes == 0
        # samples / events keys come from repo.diagnose_stats.
        assert report.samples == 0
        assert report.events == 0
        # ignored_reload_fields comes from the daemon's diagnose payload.
        assert "ignored_reload_fields" in report.extra
    finally:
        await _teardown(stack)


async def test_request_id_increments_across_calls(repo: Repository) -> None:
    """The client's monotonic id propagates to each request line."""
    received_ids: list[Any] = []

    stack = await _build_stack(repo)
    try:
        # Capture each request's id by wrapping the daemon's list_probes
        # to read structlog's contextvar (server binds request_id).

        original = stack.daemon.list_probes

        async def wrapped() -> Any:
            received_ids.append(structlog.contextvars.get_contextvars().get("request_id"))
            return await original()

        stack.daemon.list_probes = wrapped  # type: ignore[method-assign]

        await stack.mcp_server.list_probes()
        await stack.mcp_server.list_probes()
        await stack.mcp_server.list_probes()
        assert received_ids == [1, 2, 3]
    finally:
        await _teardown(stack)


async def test_in_session_disconnect_surfaces_structured_error(repo: Repository) -> None:
    """When the daemon goes away mid-session, the next call surfaces a structured error.

    Simulates the daemon-died-mid-cook chaos case: the wire-level
    disconnect must come out as a :class:`ToolError` (mapped from
    :class:`DaemonUnreachableError` or :class:`DaemonTimeoutError`),
    never as a hang.

    Implementation note: closing the client side first before stopping
    the server is required because ``SocketServer.stop`` waits for its
    accept-loop handlers to exit, and those handlers block on
    ``reader.readline()`` until the peer closes. Closing the client
    surfaces EOF to the handler so it can return cleanly.
    """
    stack = await _build_stack(repo, seed_serial="ABCD")
    server_stopped = False
    try:
        # Sanity: first call works.
        await stack.mcp_server.list_probes()

        # Forcibly close the client's underlying writer (leaving the
        # client object intact with ``_connected_once = True``). This
        # mirrors what would happen if the daemon's accept loop closed
        # this connection — the next ``call`` should reconnect lazily.
        # Then stop the server so the reconnect attempt fails.
        await stack.client.close()
        await stack.server.stop()
        server_stopped = True

        # Set a tighter startup wait so the reconnect doesn't wait the
        # default 10s for a daemon that's never coming back.
        stack.client._startup_wait_override = 0.5  # type: ignore[attr-defined]
        # Reset the connected-once flag so the next call goes through
        # the bounded startup wait path (matches a fresh client trying
        # to reconnect).
        stack.client._connected_once = False  # type: ignore[attr-defined]

        with pytest.raises(ToolError) as exc_info:
            await stack.mcp_server.list_probes()
        msg = str(exc_info.value)
        assert "daemon_unreachable" in msg
    finally:
        await stack.client.close()
        if not server_stopped:
            await stack.server.stop()
        with contextlib.suppress(OSError):
            stack.socket_path.parent.rmdir()


async def test_lifespan_drives_full_roundtrip_when_used_directly(repo: Repository) -> None:
    """Sanity check: the lifespan-style construction also works.

    Rather than ``set_client_for_testing``, run the actual FastMCP
    lifespan with a client_factory that points at our running socket.
    """
    cfg = DaemonConfig(allow_writes=True)
    daemon = Daemon(repository=repo, config=cfg, dispatcher=NullDispatcher())
    sup = _StubSupervisor(probe_serial="ZZZ")
    daemon._supervisors["ZZZ"] = sup  # type: ignore[assignment]
    daemon.snapshots["ZZZ"] = ProbeSnapshot(serial="ZZZ", connection_state="connected")
    daemon._started_at_ms = 1  # type: ignore[assignment]

    socket_path = _short_socket_path()
    server = SocketServer(daemon=daemon, repository=repo, socket_path=socket_path)
    await server.start()
    try:

        def factory() -> DaemonSocketClient:
            return DaemonSocketClient(socket_path, startup_wait_seconds=2.0)

        mcp_server = MeatMCPServer(client_factory=factory)
        async with mcp_server.mcp.settings.lifespan(mcp_server.mcp):  # type: ignore[arg-type, misc]
            probes = await mcp_server.list_probes()
            assert len(probes) == 1
            assert probes[0].serial == "ZZZ"
    finally:
        await server.stop()
        with contextlib.suppress(OSError):
            socket_path.parent.rmdir()
