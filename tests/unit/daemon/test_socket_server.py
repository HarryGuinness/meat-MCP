"""Unit tests for the U9 Unix socket JSON-line RPC server.

These tests pass a stub daemon (small dataclass implementing the
``_DaemonLike`` surface) so we can drive every dispatch path without
spinning up real BLE or signal handlers. The repository is a real
:class:`Repository` opened in ``tmp_path`` so the
``meta.socket_protocol_version`` write is exercised end-to-end.

Important: these tests only spin up small numbers of connections at a
time and tear down quickly. We avoid real-world timing brittleness
(rate-limit overflow, parse-error counter) by injecting time / fake
inputs rather than wall-clocking.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import stat
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from meat_mcp.ble.errors import OutOfRangeError
from meat_mcp.daemon.service import (
    ProbeDisconnectedError,
    ProbeSnapshot,
    ProbeUnknownError,
    WriteDisabledError,
)
from meat_mcp.daemon.socket_server import (
    MAX_CONCURRENT_CONNECTIONS,
    MAX_CONSECUTIVE_PARSE_ERRORS,
    MAX_LINE_BYTES,
    SOCKET_PROTOCOL_VERSION,
    DaemonAlreadyRunningError,
    SocketServer,
    _SlidingWindowLimiter,
    acquire_pid_file,
)
from meat_mcp.storage import Repository

# --- stub daemon ---------------------------------------------------------


@dataclass
class StubDaemon:
    """Minimal daemon-like for socket tests.

    Records every call so we can assert dispatch reached the right method.
    """

    snapshots: dict[str, ProbeSnapshot] = field(default_factory=dict)
    allow_writes: bool = True
    set_target_calls: list[tuple[str, float]] = field(default_factory=list)
    set_alarms_calls: list[str] = field(default_factory=list)
    reset_cook_calls: list[str] = field(default_factory=list)
    out_of_range_on_target: bool = False
    write_disabled: bool = False
    diagnose_payload: dict[str, Any] = field(default_factory=lambda: {"probes": 0, "samples": 0})

    async def list_probes(self) -> list[ProbeSnapshot]:
        return list(self.snapshots.values())

    async def get_status(self, probe_serial: str) -> ProbeSnapshot:
        snap = self.snapshots.get(probe_serial)
        if snap is None:
            raise ProbeUnknownError(probe_serial)
        return snap

    async def set_target(self, probe_serial: str, temp_c: float) -> None:
        if self.write_disabled:
            raise WriteDisabledError("allow_writes is disabled")
        if probe_serial not in self.snapshots:
            raise ProbeUnknownError(probe_serial)
        if self.out_of_range_on_target:
            raise OutOfRangeError("set_point", temp_c, low=0.0, high=110.0, unit="C")
        snap = self.snapshots[probe_serial]
        if snap.connection_state != "connected":
            raise ProbeDisconnectedError(probe_serial)
        self.set_target_calls.append((probe_serial, temp_c))

    async def set_alarms(self, probe_serial: str) -> None:
        if self.write_disabled:
            raise WriteDisabledError("allow_writes is disabled")
        self.set_alarms_calls.append(probe_serial)

    async def reset_cook(self, probe_serial: str) -> None:
        self.reset_cook_calls.append(probe_serial)

    async def diagnose_stats(self) -> dict[str, Any]:
        return dict(self.diagnose_payload)


# --- fixtures ------------------------------------------------------------


def _short_socket_path(tmp_path: Path, name: str = "d.sock") -> Path:
    """Return a Unix-socket path short enough for the 104-char limit on macOS.

    pytest tmp_path can be quite long; we use a private temp dir with a
    short prefix to stay under sun_path's 104-byte ceiling.
    """
    import tempfile

    # Use mkdtemp with a short prefix in /tmp.
    base = Path(tempfile.mkdtemp(prefix="mmcp", dir="/tmp"))
    return base / name


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[Repository]:
    db = await Repository.open(tmp_path / "meat.db")
    try:
        yield db
    finally:
        await db.close()


async def _start_server(
    daemon: StubDaemon,
    repo: Repository,
    *,
    socket_path: Path | None = None,
    peer_creds_fn: Any = None,
    expected_uid_fn: Any = None,
) -> SocketServer:
    sp = socket_path or _short_socket_path(Path("/tmp"))
    kwargs: dict[str, Any] = {
        "daemon": daemon,
        "repository": repo,
        "socket_path": sp,
    }
    if peer_creds_fn is not None:
        kwargs["peer_creds_fn"] = peer_creds_fn
    if expected_uid_fn is not None:
        kwargs["expected_uid_fn"] = expected_uid_fn
    server = SocketServer(**kwargs)
    await server.start()
    return server


async def _send_request(socket_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    reader, writer = await asyncio.open_unix_connection(str(socket_path))
    try:
        writer.write((json.dumps(payload) + "\n").encode("utf-8"))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=2.0)
        result: dict[str, Any] = json.loads(line)
        return result
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


# --- happy-path tests ----------------------------------------------------


async def test_server_starts_with_correct_modes_and_protocol_version(
    repo: Repository,
) -> None:
    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        socket_path = server.socket_path

        # Socket file mode is 0o600.
        st = os.stat(socket_path)
        assert stat.S_IMODE(st.st_mode) == 0o600

        # Parent dir is 0o700.
        parent_st = os.stat(socket_path.parent)
        assert stat.S_IMODE(parent_st.st_mode) == 0o700

        # PID file exists, mode 0o600.
        assert server.pid_file is not None
        pid_st = os.stat(server.pid_file)
        assert stat.S_IMODE(pid_st.st_mode) == 0o600

        # meta.socket_protocol_version is 1.
        async with repo._conn.execute(
            "SELECT value FROM meta WHERE key = ?", ("socket_protocol_version",)
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
        assert int(row[0]) == SOCKET_PROTOCOL_VERSION
    finally:
        await server.stop()


async def test_list_probes_empty_and_populated(repo: Repository) -> None:
    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        # Empty.
        resp = await _send_request(server.socket_path, {"id": 1, "op": "list_probes"})
        assert resp["id"] == 1
        assert resp["ok"] is True
        assert resp["data"]["probes"] == []

        # Populated.
        daemon.snapshots["ABCD1234"] = ProbeSnapshot(
            serial="ABCD1234",
            session_id=42,
            cook_id=7,
            last_status_ts_ms=1_000,
            connection_state="connected",
            rssi=-60,
        )
        resp = await _send_request(server.socket_path, {"id": 2, "op": "list_probes"})
        assert resp["id"] == 2
        assert resp["ok"] is True
        probes = resp["data"]["probes"]
        assert len(probes) == 1
        assert probes[0]["serial"] == "ABCD1234"
        assert probes[0]["session_id"] == 42
        assert probes[0]["cook_id"] == 7
        assert probes[0]["connection_state"] == "connected"
    finally:
        await server.stop()


async def test_get_status_unknown_probe_maps_to_unknown_probe(
    repo: Repository,
) -> None:
    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        resp = await _send_request(
            server.socket_path,
            {"id": 9, "op": "get_status", "args": {"probe_serial": "NOPE"}},
        )
        assert resp["id"] == 9
        assert resp["ok"] is False
        assert resp["error"]["code"] == "unknown_probe"
    finally:
        await server.stop()


async def test_get_status_returns_age_field(repo: Repository) -> None:
    daemon = StubDaemon()
    daemon.snapshots["ABCD"] = ProbeSnapshot(
        serial="ABCD", last_status_ts_ms=1_000, connection_state="connected"
    )

    # Fix time so age is deterministic.
    server = SocketServer(
        daemon=daemon,
        repository=repo,
        socket_path=_short_socket_path(Path("/tmp")),
        now_ms_fn=lambda: 5_000,
    )
    await server.start()
    try:
        resp = await _send_request(
            server.socket_path,
            {"id": 1, "op": "get_status", "args": {"probe_serial": "ABCD"}},
        )
        assert resp["ok"] is True
        assert resp["data"]["last_sample_age_ms"] == 4_000
    finally:
        await server.stop()


async def test_set_target_write_disabled(repo: Repository) -> None:
    daemon = StubDaemon(write_disabled=True)
    server = await _start_server(daemon, repo)
    try:
        resp = await _send_request(
            server.socket_path,
            {
                "id": 1,
                "op": "set_target",
                "args": {"probe_serial": "ABCD", "temp_c": 95.0},
            },
        )
        assert resp["ok"] is False
        assert resp["error"]["code"] == "write_disabled"
    finally:
        await server.stop()


async def test_set_target_out_of_range(repo: Repository) -> None:
    daemon = StubDaemon(out_of_range_on_target=True)
    daemon.snapshots["ABCD"] = ProbeSnapshot(serial="ABCD", connection_state="connected")
    server = await _start_server(daemon, repo)
    try:
        resp = await _send_request(
            server.socket_path,
            {
                "id": 5,
                "op": "set_target",
                "args": {"probe_serial": "ABCD", "temp_c": 999.0},
            },
        )
        assert resp["ok"] is False
        assert resp["error"]["code"] == "out_of_range"
    finally:
        await server.stop()


async def test_diagnose_returns_payload(repo: Repository) -> None:
    daemon = StubDaemon(diagnose_payload={"probes": 3, "uptime_ms": 12_345})
    server = await _start_server(daemon, repo)
    try:
        resp = await _send_request(server.socket_path, {"id": 1, "op": "diagnose"})
        assert resp["ok"] is True
        assert resp["data"] == {"probes": 3, "uptime_ms": 12_345}
    finally:
        await server.stop()


async def test_set_alarms_and_reset_cook_round_trip(repo: Repository) -> None:
    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        resp = await _send_request(
            server.socket_path,
            {"id": 1, "op": "set_alarms", "args": {"probe_serial": "AA"}},
        )
        assert resp["ok"] is True
        assert daemon.set_alarms_calls == ["AA"]

        resp = await _send_request(
            server.socket_path,
            {"id": 2, "op": "reset_cook", "args": {"probe_serial": "BB"}},
        )
        assert resp["ok"] is True
        assert daemon.reset_cook_calls == ["BB"]
    finally:
        await server.stop()


# --- edge cases ----------------------------------------------------------


async def test_stale_socket_reclaim(repo: Repository) -> None:
    """A leftover socket file from a prior crash is unlinked + rebound."""
    sp = _short_socket_path(Path("/tmp"))
    sp.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sp.parent, 0o700)

    # Create a stale socket file with no listener.
    sp.touch()
    assert sp.exists()

    daemon = StubDaemon()
    server = SocketServer(daemon=daemon, repository=repo, socket_path=sp)
    await server.start()
    try:
        assert server.is_serving
        # And we can actually connect through it.
        resp = await _send_request(sp, {"id": 1, "op": "list_probes"})
        assert resp["ok"] is True
    finally:
        await server.stop()


async def test_pid_file_blocks_second_start(repo: Repository) -> None:
    """A live PID file → DaemonAlreadyRunningError."""
    sp = _short_socket_path(Path("/tmp"))
    sp.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sp.parent, 0o700)
    pid_file = sp.parent / "daemon.pid"

    # Pretend a live daemon owns the PID file: write our own pid (which
    # is definitely alive). We can use os.getpid() — acquire_pid_file
    # will refuse if the existing PID is alive AND not our own. So write
    # a different live pid: PID 1 is always alive on POSIX systems.
    pid_file.write_text("1\n")
    os.chmod(pid_file, 0o600)

    daemon = StubDaemon()
    server = SocketServer(daemon=daemon, repository=repo, socket_path=sp, pid_file=pid_file)
    with pytest.raises(DaemonAlreadyRunningError):
        await server.start()
    # PID file must be left intact for the actual running daemon.
    assert pid_file.exists()
    assert pid_file.read_text().strip() == "1"


async def test_stale_pid_file_is_reclaimed(repo: Repository) -> None:
    """A PID file pointing at a dead process is replaced atomically."""
    sp = _short_socket_path(Path("/tmp"))
    sp.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sp.parent, 0o700)
    pid_file = sp.parent / "daemon.pid"

    # PID that is virtually guaranteed to not exist.
    pid_file.write_text("999999\n")

    # Should claim the PID file successfully.
    acquire_pid_file(pid_file)
    assert pid_file.read_text().strip() == str(os.getpid())


async def test_too_many_connections(repo: Repository) -> None:
    """The 9th concurrent connection is refused; the first 8 keep working."""
    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        # Open 8 connections and hold them open.
        connections: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
        for _ in range(MAX_CONCURRENT_CONNECTIONS):
            r, w = await asyncio.open_unix_connection(str(server.socket_path))
            connections.append((r, w))

        # Allow accept loop to register all 8 connections.
        await asyncio.sleep(0.05)

        # 9th: server should write a refusal then close.
        r9, w9 = await asyncio.open_unix_connection(str(server.socket_path))
        try:
            line = await asyncio.wait_for(r9.readline(), timeout=2.0)
        finally:
            w9.close()
            with contextlib.suppress(Exception):
                await w9.wait_closed()
        payload = json.loads(line)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "too_many_connections"

        # First 8 still work — pick the first one and round-trip a request.
        r0, w0 = connections[0]
        w0.write(b'{"id": 100, "op": "list_probes"}\n')
        await w0.drain()
        line = await asyncio.wait_for(r0.readline(), timeout=2.0)
        resp = json.loads(line)
        assert resp["ok"] is True

        for _r, w in connections:
            w.close()
            with contextlib.suppress(Exception):
                await w.wait_closed()
    finally:
        await server.stop()


async def test_request_too_large_then_recovers(repo: Repository) -> None:
    """65 KB + 1 byte rejected with request_too_large; conn stays alive."""
    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        reader, writer = await asyncio.open_unix_connection(str(server.socket_path))
        try:
            # Send an oversized line (filler in args.padding).
            oversize = MAX_LINE_BYTES + 100
            big_payload = (
                '{"id": 1, "op": "list_probes", "padding": "' + "x" * oversize + '"}\n'
            ).encode("utf-8")
            writer.write(big_payload)
            await writer.drain()

            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            err = json.loads(line)
            assert err["ok"] is False
            assert err["error"]["code"] == "request_too_large"

            # Same connection, valid request.
            writer.write(b'{"id": 2, "op": "list_probes"}\n')
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            resp = json.loads(line)
            assert resp["ok"] is True
            assert resp["id"] == 2
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    finally:
        await server.stop()


async def test_max_size_request_accepted(repo: Repository) -> None:
    """A 65 KB line (right at the limit) is accepted."""
    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        reader, writer = await asyncio.open_unix_connection(str(server.socket_path))
        try:
            # Build a request that, with newline, is exactly MAX_LINE_BYTES.
            base = '{"id": 3, "op": "list_probes", "padding": ""}'
            base_len = len(base.encode("utf-8"))
            # Fit padding so total + '\n' == MAX_LINE_BYTES.
            pad_len = MAX_LINE_BYTES - base_len - 1
            assert pad_len > 0
            payload = (
                '{"id": 3, "op": "list_probes", "padding": "'
                + "x" * (pad_len - len('{"id": 3, "op": "list_probes", "padding": ""}'))
                + '"}'
            )
            # Recompute pad until exact length.
            target = MAX_LINE_BYTES - 1  # leave room for '\n'
            template_a = '{"id": 3, "op": "list_probes", "padding": "'
            template_b = '"}'
            pad = "x" * (target - len(template_a.encode()) - len(template_b.encode()))
            payload = template_a + pad + template_b
            assert len(payload.encode("utf-8")) == target
            writer.write(payload.encode("utf-8") + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            resp = json.loads(line)
            assert resp["ok"] is True
            assert resp["id"] == 3
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    finally:
        await server.stop()


# --- error paths ---------------------------------------------------------


async def test_cross_uid_connection_rejected(repo: Repository) -> None:
    """A peer whose UID != ours is closed at accept (no response)."""
    daemon = StubDaemon()

    # Patch the peer-creds probe to lie that the peer has a wrong UID.
    def fake_creds(_sock: socket.socket) -> tuple[int, int | None]:
        return (os.geteuid() + 1, 12_345)

    sp = _short_socket_path(Path("/tmp"))

    # Self-check would be rejected too, so override expected_uid_fn to
    # match the lying creds. That way the listener accepts our self-check
    # but rejects everything else (i.e., when peer_creds_fn returns
    # something other than what expected_uid_fn reports). To get distinct
    # behavior, we use a one-shot peer_creds_fn that returns the real
    # UID once (for the self-check), then the wrong UID for the test
    # connection.
    call_state = {"calls": 0}

    def gated_creds(sock: socket.socket) -> tuple[int, int | None]:
        call_state["calls"] += 1
        if call_state["calls"] == 1:
            # Self-check: pretend we matched.
            return (os.geteuid(), os.getpid())
        return fake_creds(sock)

    server = SocketServer(
        daemon=daemon,
        repository=repo,
        socket_path=sp,
        peer_creds_fn=gated_creds,
    )
    await server.start()
    try:
        # New connection — server should peek the peer UID and close
        # immediately. The contract is "no response, connection rejected"
        # — how that surfaces is platform-specific:
        #   - macOS / BSD: reading yields EOF (b"") cleanly.
        #   - Linux: reading raises ConnectionResetError when there's any
        #     in-flight pending data; cleanly closed sockets yield EOF.
        # We accept either as "rejected". We also avoid sending a request
        # before reading: on Linux that turns the close into ECONNRESET
        # against a kernel that's already processed the server's FIN.
        reader, writer = await asyncio.open_unix_connection(str(sp))
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                assert line == b"", f"expected EOF, got {line!r}"
            except ConnectionResetError:
                # Linux surfaces the server-side close as ECONNRESET; the
                # connection is rejected exactly as intended.
                pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    finally:
        await server.stop()


async def test_parse_error_keeps_connection_open(repo: Repository) -> None:
    """A single bad message → daemon_protocol_error response, conn stays."""
    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        reader, writer = await asyncio.open_unix_connection(str(server.socket_path))
        try:
            writer.write(b"not-json garbage\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            err = json.loads(line)
            assert err["ok"] is False
            assert err["error"]["code"] == "daemon_protocol_error"

            # Connection still alive — round-trip a real request.
            writer.write(b'{"id": 99, "op": "list_probes"}\n')
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            resp = json.loads(line)
            assert resp["ok"] is True
            assert resp["id"] == 99
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    finally:
        await server.stop()


async def test_consecutive_parse_errors_close_connection(repo: Repository) -> None:
    """After MAX_CONSECUTIVE_PARSE_ERRORS bad messages the conn is closed."""
    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        reader, writer = await asyncio.open_unix_connection(str(server.socket_path))
        try:
            # Send N bad messages, expect N error responses, then EOF.
            for _ in range(MAX_CONSECUTIVE_PARSE_ERRORS):
                writer.write(b"garbage\n")
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                err = json.loads(line)
                assert err["error"]["code"] == "daemon_protocol_error"

            # Next read should get EOF.
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            assert line == b""
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    finally:
        await server.stop()


# --- rate limiter (unit test for the helper) -----------------------------


def test_sliding_window_limiter_basic() -> None:
    fake_now = [0.0]

    def now() -> float:
        return fake_now[0]

    limiter = _SlidingWindowLimiter(budget=3, window=1.0, now=now)
    assert limiter.allow()
    assert limiter.allow()
    assert limiter.allow()
    # 4th in same window: denied.
    assert not limiter.allow()
    # Advance past window: re-allowed.
    fake_now[0] = 1.5
    assert limiter.allow()


# --- rate-limit smoke through the server using a small budget ----------


async def test_rate_limit_returns_rate_limited(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patch RATE_LIMIT_PER_SECOND down to 1 to exercise the path quickly."""
    from meat_mcp.daemon import socket_server as ss

    monkeypatch.setattr(ss, "RATE_LIMIT_PER_SECOND", 1)

    daemon = StubDaemon()
    server = await _start_server(daemon, repo)
    try:
        reader, writer = await asyncio.open_unix_connection(str(server.socket_path))
        try:
            # First request: ok.
            writer.write(b'{"id": 1, "op": "list_probes"}\n')
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            assert json.loads(line)["ok"] is True

            # Second request immediately: rate-limited.
            writer.write(b'{"id": 2, "op": "list_probes"}\n')
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            err = json.loads(line)
            assert err["ok"] is False
            assert err["error"]["code"] == "rate_limited"
            assert err["id"] == 2
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    finally:
        await server.stop()
