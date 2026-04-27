"""Unit tests for :class:`DaemonSocketClient`.

These tests stand up a small ``asyncio.start_unix_server`` stub that
echoes canned responses and assert behaviour:

- Bounded startup wait (env-overridable).
- Per-call timeouts.
- In-session disconnect → one retry, then unreachable.
- ``RemoteError`` propagation.
- ``request_id`` bound to structlog contextvars during a call.

The stub is intentionally minimal: one op handler per request line. We
keep socket paths short (``/tmp/mmcp_*``) to dodge macOS's 104-byte
``sun_path`` ceiling that ``pytest``'s ``tmp_path`` would otherwise
blow through on long usernames.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import structlog

from meat_mcp.mcp_server.client import (
    DEFAULT_STARTUP_WAIT_SECONDS,
    DaemonSocketClient,
    DaemonTimeoutError,
    DaemonUnreachableError,
    RemoteError,
    RpcProtocolError,
    _startup_wait_seconds,
)


def _short_socket_path() -> Path:
    """Short Unix-socket path under macOS's 104-byte limit."""
    base = Path(tempfile.mkdtemp(prefix="mmcp", dir="/tmp"))
    return base / "d.sock"


# Stub server -------------------------------------------------------------


class _StubServer:
    """Tiny JSON-line server. Calls a handler per parsed request.

    Tracks per-connection tasks so :meth:`stop` can cancel them
    explicitly — ``Server.close()`` alone does not cancel running
    handlers, which would otherwise hang the test loop when a handler
    is intentionally blocked (``never_respond``).
    """

    def __init__(
        self,
        socket_path: Path,
        handler: Callable[[dict[str, Any]], dict[str, Any] | None],
        *,
        close_after_first: bool = False,
        never_respond: bool = False,
        delay_seconds: float = 0.0,
    ) -> None:
        self.socket_path = socket_path
        self._handler = handler
        self._close_after_first = close_after_first
        self._never_respond = never_respond
        self._delay = delay_seconds
        self._server: asyncio.base_events.Server | None = None
        self._handler_tasks: set[asyncio.Task[None]] = set()
        self.received: list[dict[str, Any]] = []

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._dispatch, path=str(self.socket_path))

    async def stop(self) -> None:
        # Cancel pending handler tasks first so ``never_respond`` waiters
        # don't keep the loop alive after the test finishes.
        for task in list(self._handler_tasks):
            task.cancel()
        for task in list(self._handler_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._handler_tasks.clear()

        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()

    async def _dispatch(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handler_tasks.add(task)
        try:
            await self._handle(reader, writer)
        finally:
            if task is not None:
                self._handler_tasks.discard(task)

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        first = True
        try:
            while True:
                line = await reader.readline()
                if not line:
                    return
                request = json.loads(line)
                self.received.append(request)
                if self._delay:
                    await asyncio.sleep(self._delay)
                if self._never_respond:
                    # Hold the connection open without replying. The
                    # outer cancel from ``stop()`` will unblock us.
                    await asyncio.Event().wait()
                response = self._handler(request)
                if response is not None:
                    writer.write((json.dumps(response) + "\n").encode("utf-8"))
                    await writer.drain()
                if self._close_after_first and first:
                    return
                first = False
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            return
        finally:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()


@pytest.fixture
async def stub_socket_path() -> AsyncIterator[Path]:
    """Yields a short, deletable socket path."""
    path = _short_socket_path()
    yield path
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    with contextlib.suppress(OSError):
        path.parent.rmdir()


# Helpers -----------------------------------------------------------------


def _ok(request_id: int, data: dict[str, Any]) -> dict[str, Any]:
    return {"id": request_id, "ok": True, "data": data}


def _err(request_id: int, code: str, message: str) -> dict[str, Any]:
    return {"id": request_id, "ok": False, "error": {"code": code, "message": message}}


# Tests -------------------------------------------------------------------


async def test_call_round_trips_request_id_and_returns_data(stub_socket_path: Path) -> None:
    def handler(req: dict[str, Any]) -> dict[str, Any]:
        return _ok(req["id"], {"probes": [{"serial": "ABCD", "connection_state": "connected"}]})

    server = _StubServer(stub_socket_path, handler)
    await server.start()
    try:
        async with DaemonSocketClient(stub_socket_path, startup_wait_seconds=2.0) as client:
            data = await client.call("list_probes")
        assert data == {"probes": [{"serial": "ABCD", "connection_state": "connected"}]}
        assert server.received[0]["op"] == "list_probes"
        assert server.received[0]["id"] == 1
    finally:
        await server.stop()


async def test_id_counter_increments_monotonically(stub_socket_path: Path) -> None:
    def handler(req: dict[str, Any]) -> dict[str, Any]:
        return _ok(req["id"], {"probes": []})

    server = _StubServer(stub_socket_path, handler)
    await server.start()
    try:
        async with DaemonSocketClient(stub_socket_path, startup_wait_seconds=2.0) as client:
            await client.call("list_probes")
            await client.call("list_probes")
            await client.call("list_probes")
        ids = [r["id"] for r in server.received]
        assert ids == [1, 2, 3]
    finally:
        await server.stop()


async def test_bounded_startup_wait_succeeds_when_socket_appears_late(
    monkeypatch: pytest.MonkeyPatch,
    stub_socket_path: Path,
) -> None:
    """First call should retry until daemon comes up — within the env-configured ceiling."""
    monkeypatch.setenv("MEAT_MCP_STARTUP_WAIT_SECONDS", "2")

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        return _ok(req["id"], {"probes": []})

    server = _StubServer(stub_socket_path, handler)

    async def delayed_start() -> None:
        await asyncio.sleep(0.5)
        await server.start()

    started = asyncio.create_task(delayed_start())
    try:
        async with DaemonSocketClient(stub_socket_path) as client:
            data = await client.call("list_probes")
        assert data == {"probes": []}
    finally:
        await started
        await server.stop()


async def test_bounded_startup_wait_exhausts_when_socket_never_appears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the socket never appears, the call raises DaemonUnreachableError."""
    monkeypatch.setenv("MEAT_MCP_STARTUP_WAIT_SECONDS", "0.5")
    nonexistent = Path("/tmp") / f"mmcp-never-{os.getpid()}.sock"
    with contextlib.suppress(FileNotFoundError):
        nonexistent.unlink()

    client = DaemonSocketClient(nonexistent)
    t0 = time.monotonic()
    with pytest.raises(DaemonUnreachableError) as exc_info:
        await client.call("list_probes")
    elapsed = time.monotonic() - t0
    # We should be very close to the ceiling and definitely not zero.
    assert 0.4 <= elapsed <= 1.5
    assert exc_info.value.socket_path == nonexistent
    await client.close()


async def test_constructor_startup_wait_override_short_circuits_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Constructor override beats the env var."""
    monkeypatch.setenv("MEAT_MCP_STARTUP_WAIT_SECONDS", "30")
    nonexistent = Path("/tmp") / f"mmcp-never2-{os.getpid()}.sock"
    with contextlib.suppress(FileNotFoundError):
        nonexistent.unlink()

    client = DaemonSocketClient(nonexistent, startup_wait_seconds=0.3)
    t0 = time.monotonic()
    with pytest.raises(DaemonUnreachableError):
        await client.call("list_probes")
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    await client.close()


async def test_in_session_disconnect_retries_once_then_succeeds(
    stub_socket_path: Path,
) -> None:
    """Stub closes after first reply → second call reconnects, retries, succeeds."""
    call_seen = 0

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_seen
        call_seen += 1
        return _ok(req["id"], {"hit": call_seen})

    server = _StubServer(stub_socket_path, handler, close_after_first=True)
    await server.start()
    try:
        async with DaemonSocketClient(stub_socket_path, startup_wait_seconds=2.0) as client:
            first = await client.call("list_probes")
            assert first == {"hit": 1}
            # Stub closes; client should reconnect and retry.
            second = await client.call("list_probes")
            assert second == {"hit": 2}
    finally:
        await server.stop()


async def test_in_session_two_disconnects_surface_unreachable(
    stub_socket_path: Path,
) -> None:
    """Two consecutive disconnects in one call → DaemonUnreachableError."""

    class _Counter:
        n = 0

    counter = _Counter()

    def handler(req: dict[str, Any]) -> dict[str, Any] | None:
        # Always close immediately without responding to surface
        # ``IncompleteReadError`` from the client's readline.
        counter.n += 1
        return None  # never reply

    # Use a stub that closes immediately.
    class _ImmediateCloseStub:
        def __init__(self, path: Path) -> None:
            self.path = path
            self._server: asyncio.base_events.Server | None = None
            self.connections = 0

        async def start(self) -> None:
            self._server = await asyncio.start_unix_server(self._handle, path=str(self.path))

        async def stop(self) -> None:
            if self._server is not None:
                self._server.close()
                with contextlib.suppress(Exception):
                    await self._server.wait_closed()
            with contextlib.suppress(FileNotFoundError):
                self.path.unlink()

        async def _handle(
            self,
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> None:
            self.connections += 1
            # Drain one line, then close.
            with contextlib.suppress(Exception):
                _ = await reader.readline()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    stub = _ImmediateCloseStub(stub_socket_path)
    await stub.start()
    try:
        async with DaemonSocketClient(stub_socket_path, startup_wait_seconds=2.0) as client:
            with pytest.raises(DaemonUnreachableError):
                await client.call("list_probes")
        # We expect at least two connections from the retry loop.
        assert stub.connections >= 2
    finally:
        await stub.stop()
        _ = counter  # quiet unused-counter linter


async def test_read_tool_timeout_raises_daemon_timeout(stub_socket_path: Path) -> None:
    """When the daemon never responds, a read tool times out within the configured window."""

    def handler(_req: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover - won't run
        return {}

    server = _StubServer(stub_socket_path, handler, never_respond=True)
    await server.start()
    try:
        async with DaemonSocketClient(
            stub_socket_path,
            startup_wait_seconds=2.0,
            read_timeout_seconds=0.3,
        ) as client:
            t0 = time.monotonic()
            with pytest.raises(DaemonTimeoutError) as exc_info:
                await client.call("list_probes")
            elapsed = time.monotonic() - t0
        assert exc_info.value.op == "list_probes"
        assert exc_info.value.timeout_seconds == 0.3
        # Should hit the timeout in roughly that window.
        assert 0.25 <= elapsed <= 1.0
    finally:
        await server.stop()


async def test_write_tool_uses_longer_timeout(stub_socket_path: Path) -> None:
    """Write ops use the write timeout, not the read timeout."""

    def handler(_req: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover - won't run
        return {}

    server = _StubServer(stub_socket_path, handler, never_respond=True)
    await server.start()
    try:
        async with DaemonSocketClient(
            stub_socket_path,
            startup_wait_seconds=2.0,
            read_timeout_seconds=0.05,
            write_timeout_seconds=0.4,
        ) as client:
            t0 = time.monotonic()
            with pytest.raises(DaemonTimeoutError) as exc_info:
                await client.call("set_target", {"probe_serial": "X", "temp_c": 50.0})
            elapsed = time.monotonic() - t0
        assert exc_info.value.op == "set_target"
        assert exc_info.value.timeout_seconds == 0.4
        # Should use the LONGER timeout, not the shorter read one.
        assert elapsed >= 0.3
    finally:
        await server.stop()


async def test_remote_error_propagation(stub_socket_path: Path) -> None:
    """``ok: false`` becomes a structured ``RemoteError(code, message)``."""

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        return _err(req["id"], "unknown_probe", "no probe named XYZ")

    server = _StubServer(stub_socket_path, handler)
    await server.start()
    try:
        async with DaemonSocketClient(stub_socket_path, startup_wait_seconds=2.0) as client:
            with pytest.raises(RemoteError) as exc_info:
                await client.call("get_status", {"probe_serial": "XYZ"})
        assert exc_info.value.code == "unknown_probe"
        assert exc_info.value.message == "no probe named XYZ"
    finally:
        await server.stop()


async def test_id_mismatch_raises_protocol_error(stub_socket_path: Path) -> None:
    """A response with a wrong id is rejected — not silently ignored."""

    def handler(_req: dict[str, Any]) -> dict[str, Any]:
        return {"id": 999, "ok": True, "data": {"probes": []}}

    server = _StubServer(stub_socket_path, handler)
    await server.start()
    try:
        async with DaemonSocketClient(stub_socket_path, startup_wait_seconds=2.0) as client:
            with pytest.raises(RpcProtocolError):
                await client.call("list_probes")
    finally:
        await server.stop()


async def test_non_json_line_raises_protocol_error(stub_socket_path: Path) -> None:
    class _GarbageStub:
        def __init__(self, path: Path) -> None:
            self.path = path
            self._server: asyncio.base_events.Server | None = None

        async def start(self) -> None:
            self._server = await asyncio.start_unix_server(self._handle, path=str(self.path))

        async def stop(self) -> None:
            if self._server is not None:
                self._server.close()
                with contextlib.suppress(Exception):
                    await self._server.wait_closed()
            with contextlib.suppress(FileNotFoundError):
                self.path.unlink()

        async def _handle(
            self,
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> None:
            try:
                await reader.readline()
                writer.write(b"this is not json\n")
                await writer.drain()
            finally:
                with contextlib.suppress(Exception):
                    writer.close()
                    await writer.wait_closed()

    stub = _GarbageStub(stub_socket_path)
    await stub.start()
    try:
        async with DaemonSocketClient(stub_socket_path, startup_wait_seconds=2.0) as client:
            with pytest.raises(RpcProtocolError):
                await client.call("list_probes")
    finally:
        await stub.stop()


async def test_request_id_is_bound_to_structlog_during_call(
    stub_socket_path: Path,
) -> None:
    """``request_id`` is in structlog's contextvars while a call is mid-flight."""
    seen: list[Any] = []

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        # Capture what's in structlog's contextvars while the request
        # is being handled. This simulates inspecting the binding from
        # any code that runs synchronously between send and receive.
        bound = structlog.contextvars.get_contextvars()
        seen.append(bound.get("request_id"))
        return _ok(req["id"], {"hit": True})

    server = _StubServer(stub_socket_path, handler)
    await server.start()
    try:
        # Handler runs server-side, which has its own contextvars; we
        # need to verify on the CLIENT side instead. We do that by
        # checking the binding right before await returns.
        async with DaemonSocketClient(stub_socket_path, startup_wait_seconds=2.0) as client:
            # Outside a call, no binding.
            before = structlog.contextvars.get_contextvars().get("request_id")
            assert before is None

            # Capture mid-call by patching the call to peek at contextvars.
            captured: list[Any] = []

            original_call_once = client._call_once

            async def peeking_call_once(*args: Any, **kwargs: Any) -> dict[str, Any]:
                captured.append(structlog.contextvars.get_contextvars().get("request_id"))
                return await original_call_once(*args, **kwargs)

            client._call_once = peeking_call_once  # type: ignore[assignment]
            await client.call("list_probes")

            after = structlog.contextvars.get_contextvars().get("request_id")
            assert after is None
            assert captured == [1]
    finally:
        await server.stop()


async def test_close_is_idempotent() -> None:
    client = DaemonSocketClient(_short_socket_path())
    await client.close()
    # Second close is fine.
    await client.close()
    assert not client.is_connected


async def test_startup_wait_seconds_helper_handles_bad_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bad MEAT_MCP_STARTUP_WAIT_SECONDS values fall back to default."""
    monkeypatch.setenv("MEAT_MCP_STARTUP_WAIT_SECONDS", "not-a-number")
    assert _startup_wait_seconds() == DEFAULT_STARTUP_WAIT_SECONDS
    monkeypatch.setenv("MEAT_MCP_STARTUP_WAIT_SECONDS", "-5")
    assert _startup_wait_seconds() == DEFAULT_STARTUP_WAIT_SECONDS
    monkeypatch.setenv("MEAT_MCP_STARTUP_WAIT_SECONDS", "0")
    assert _startup_wait_seconds() == DEFAULT_STARTUP_WAIT_SECONDS
    monkeypatch.setenv("MEAT_MCP_STARTUP_WAIT_SECONDS", "3.5")
    assert _startup_wait_seconds() == 3.5
    monkeypatch.delenv("MEAT_MCP_STARTUP_WAIT_SECONDS", raising=False)
    assert _startup_wait_seconds() == DEFAULT_STARTUP_WAIT_SECONDS


async def test_call_returns_empty_dict_when_data_missing(stub_socket_path: Path) -> None:
    """Daemon's bare ``{ok: True}`` ack is normalised to ``{}``."""

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        return {"id": req["id"], "ok": True}

    server = _StubServer(stub_socket_path, handler)
    await server.start()
    try:
        async with DaemonSocketClient(stub_socket_path, startup_wait_seconds=2.0) as client:
            result = await client.call("set_target", {"probe_serial": "X", "temp_c": 50.0})
        assert result == {}
    finally:
        await server.stop()
