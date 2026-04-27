"""Unix socket JSON-line RPC server for the meat-mcp daemon (U9).

This is the daemon-side of the daemon ↔ MCP socket frozen as protocol v1.
The MCP server (U6) and the CLI (U7) connect to it; this module owns:

- ``asyncio.start_unix_server`` lifecycle (socket file at ``0o600``,
  parent dir at ``0o700``).
- PID-file double-start guard (atomic ``O_CREAT|O_EXCL``) with stale-PID
  reclaim (kill(pid, 0) probe + atomic rename).
- Stale-socket reclaim (only after PID-file ownership is asserted).
- Per-platform peer-UID enforcement (Linux SO_PEERCRED / macOS
  LOCAL_PEERCRED). Cross-UID connections are closed at accept.
- Resource caps: 64 KB max line, 8 concurrent connections, 100 req/s
  per-connection sliding-window rate limit, close after 10 consecutive
  parse failures.
- JSON-line protocol v1 with the error-code taxonomy defined in the plan.
- Op dispatch into the in-process :class:`Daemon` async API.
- ``meta.socket_protocol_version = 1`` written to the repository on first
  start so future bumps can branch dispatch by negotiated version.
- ``request_id`` propagated as a structlog ``contextvars`` binding so log
  records on the daemon side stitch with the originating client request.

The server itself is NOT started by ``Daemon`` — :class:`SocketServer` is
constructed alongside the daemon (in U7's CLI entry point) and runs as a
peer task. That preserves the U9 ↔ U6 contract: the socket layer is the
only thing that knows about the wire format.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import struct
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import structlog
from platformdirs import user_data_path

from meat_mcp.ble.errors import OutOfRangeError
from meat_mcp.daemon.service import (
    Daemon,
    DaemonError,
    ProbeDisconnectedError,
    ProbeSnapshot,
    ProbeUnknownError,
    WriteDisabledError,
)

_SLOG = structlog.get_logger(__name__)

# Wire constants -----------------------------------------------------------

#: Frozen wire-protocol version recorded in ``meta.socket_protocol_version``.
SOCKET_PROTOCOL_VERSION = 1

#: Hard line ceiling (per the plan). One JSON object per line.
MAX_LINE_BYTES = 65_536

#: Max simultaneously-accepted connections before the 9th is refused.
MAX_CONCURRENT_CONNECTIONS = 8

#: Sliding-window per-connection request budget.
RATE_LIMIT_PER_SECOND = 100

#: Tolerated consecutive parse failures before we tear down a connection.
MAX_CONSECUTIVE_PARSE_ERRORS = 10

#: How long the stale-socket reclaim waits for a live listener to answer.
STALE_SOCKET_PROBE_TIMEOUT = 0.2

#: Valid op names in protocol v1.
_VALID_OPS: frozenset[str] = frozenset(
    {
        "list_probes",
        "get_status",
        "set_target",
        "set_alarms",
        "reset_cook",
        "diagnose",
    }
)

# macOS socket constants. ``socket.SOL_LOCAL`` and ``socket.LOCAL_PEEREPID``
# are not exposed in Python's ``socket`` module — hardcode the BSD values.
# These are stable per <sys/un.h>: SOL_LOCAL = 0, LOCAL_PEEREPID = 3.
_DARWIN_SOL_LOCAL = 0
_DARWIN_LOCAL_PEEREPID = 3
# socket.LOCAL_PEERCRED = 1; struct xucred is 76 bytes (cr_version u32,
# cr_uid u32, cr_ngroups short + 16*u32 groups + alignment).
_DARWIN_XUCRED_BYTES = 76


# Errors ------------------------------------------------------------------


class SocketServerError(Exception):
    """Base class for socket-server startup failures."""


class DaemonAlreadyRunningError(SocketServerError):
    """Raised when a live daemon already holds the PID file.

    The new process exits without disturbing the running daemon's socket
    or PID file.
    """

    def __init__(self, pid: int, pid_file: Path) -> None:
        self.pid = pid
        self.pid_file = pid_file
        super().__init__(f"daemon already running (pid={pid}, pid_file={pid_file})")


class PeerUidRejectedError(SocketServerError):
    """The startup self-check connected back and was rejected by us.

    This is a programming error in the peer-UID code path — we should
    accept our own UID. Surfacing it loudly prevents silent boot of a
    daemon whose access control is broken.
    """


# Daemon API protocol ------------------------------------------------------


class _DaemonLike(Protocol):
    """Structural protocol the socket server requires from a daemon-like.

    This exists for type-clarity and for the unit tests that pass a stub
    rather than the full :class:`Daemon`. The real :class:`Daemon` already
    satisfies this surface.
    """

    async def list_probes(self) -> list[ProbeSnapshot]: ...

    async def get_status(self, probe_serial: str) -> ProbeSnapshot: ...

    async def set_target(self, probe_serial: str, temp_c: float) -> None: ...

    async def set_alarms(self, probe_serial: str) -> None: ...

    async def reset_cook(self, probe_serial: str) -> None: ...

    async def diagnose_stats(self) -> dict[str, Any]: ...


# Path helpers ------------------------------------------------------------


def default_socket_path() -> Path:
    """Default Unix socket location per the plan."""
    return user_data_path("meat-mcp", appauthor=False) / "daemon.sock"


def default_pid_path(socket_path: Path) -> Path:
    """PID file lives alongside the socket."""
    return socket_path.parent / "daemon.pid"


# Peer UID ----------------------------------------------------------------


def _peer_creds_linux(sock: socket.socket) -> tuple[int, int | None]:
    """Return ``(uid, pid)`` from SO_PEERCRED on Linux.

    ``struct ucred`` is ``{pid: i32, uid: u32, gid: u32}``. UID at offset 4.
    """
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)  # type: ignore[attr-defined]
    pid, uid, _gid = struct.unpack("<iII", raw)
    return uid, pid


def _peer_creds_darwin(sock: socket.socket) -> tuple[int, int | None]:
    """Return ``(uid, pid)`` from LOCAL_PEERCRED + LOCAL_PEEREPID on macOS.

    LOCAL_PEERCRED returns ``struct xucred`` whose first two ``uint32`` are
    ``cr_version`` and ``cr_uid``. LOCAL_PEEREPID is a separate, best-effort
    call for the peer's pid.
    """
    raw = sock.getsockopt(_DARWIN_SOL_LOCAL, socket.LOCAL_PEERCRED, _DARWIN_XUCRED_BYTES)
    _ver, uid = struct.unpack_from("<II", raw, 0)
    pid: int | None = None
    try:
        pid_raw = sock.getsockopt(_DARWIN_SOL_LOCAL, _DARWIN_LOCAL_PEEREPID, 4)
        pid = struct.unpack("<i", pid_raw)[0]
    except OSError:  # pragma: no cover - best-effort
        pid = None
    return uid, pid


def get_peer_credentials(sock: socket.socket) -> tuple[int, int | None]:
    """Return ``(uid, pid_or_None)`` for the peer of an accepted Unix socket.

    Defined as a module-level function so unit tests can monkeypatch it
    without poking into the internals of accept handling.
    """
    if sys.platform == "darwin":
        return _peer_creds_darwin(sock)
    if sys.platform.startswith("linux"):
        return _peer_creds_linux(sock)
    raise SocketServerError(  # pragma: no cover - unsupported platform
        f"peer-UID enforcement not implemented on platform {sys.platform!r}"
    )


# Filesystem prep ---------------------------------------------------------


def _ensure_parent_dir(path: Path) -> None:
    """Ensure the parent directory exists at mode ``0o700``.

    Creates if missing, chmods to ``0o700`` if loose. Owner is whoever the
    process runs as.
    """
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError as exc:  # pragma: no cover - defensive
        raise SocketServerError(f"unable to chmod parent dir {parent} to 0o700: {exc}") from exc


def _write_pid_file(pid_file: Path, pid: int) -> None:
    """Atomically (re)create the PID file with mode ``0o600``.

    Writes to a sibling temp file then ``os.rename``s into place so a
    concurrent reader never observes a partial file.
    """
    tmp = pid_file.with_suffix(pid_file.suffix + ".tmp")
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC
    fd = os.open(tmp, flags, 0o600)
    try:
        os.write(fd, f"{pid}\n".encode("ascii"))
    finally:
        os.close(fd)
    os.rename(tmp, pid_file)


def _try_create_pid_file_excl(pid_file: Path, pid: int) -> bool:
    """Try ``O_CREAT|O_EXCL`` create. Returns True if newly created."""
    try:
        fd = os.open(pid_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    try:
        os.write(fd, f"{pid}\n".encode("ascii"))
    finally:
        os.close(fd)
    return True


def _is_pid_alive(pid: int) -> bool:
    """``os.kill(pid, 0)`` probe. False if pid is gone or unowned."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Another user owns the process — treat as alive (fail closed).
        return True
    return True


def _read_pid_file(pid_file: Path) -> int | None:
    try:
        text = pid_file.read_text(encoding="ascii").strip()
    except OSError:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def acquire_pid_file(pid_file: Path) -> None:
    """Acquire the PID file or raise :class:`DaemonAlreadyRunningError`.

    Logic:

    1. ``O_CREAT|O_EXCL`` create. If it succeeds, we own it.
    2. If it fails, read the existing PID. If the process is alive we
       refuse. If it's gone, atomically replace and continue.
    """
    my_pid = os.getpid()
    if _try_create_pid_file_excl(pid_file, my_pid):
        return

    existing = _read_pid_file(pid_file)
    if existing is not None and existing != my_pid and _is_pid_alive(existing):
        raise DaemonAlreadyRunningError(existing, pid_file)

    # Stale: replace it. Keep ownership even if our PID was already there
    # (e.g. test reuse) by re-writing.
    _write_pid_file(pid_file, my_pid)


async def _socket_is_live(socket_path: Path, timeout: float) -> bool:
    """Best-effort probe: does anything answer on ``socket_path``?"""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(socket_path)),
            timeout=timeout,
        )
    except (FileNotFoundError, ConnectionRefusedError, OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    _ = reader  # quiet the linter
    return True


async def reclaim_stale_socket(socket_path: Path) -> None:
    """Unlink the socket if it exists but no listener answers.

    Caller MUST have acquired the PID file first — that's the authoritative
    double-start guard. This is purely housekeeping after a crash.
    """
    if not socket_path.exists():
        return
    alive = await _socket_is_live(socket_path, STALE_SOCKET_PROBE_TIMEOUT)
    if alive:
        # Should not happen — caller asserted PID-file ownership. Fail loud.
        raise SocketServerError(
            f"socket {socket_path} is still being served despite our PID-file claim"
        )
    with contextlib.suppress(FileNotFoundError):
        socket_path.unlink()


# Rate limiter ------------------------------------------------------------


class _SlidingWindowLimiter:
    """One-second sliding-window rate limiter.

    Cheap, allocation-light, sufficient for the 100 req/s ceiling. We keep
    a deque of recent timestamps and reject if its size exceeds the budget
    after evicting entries older than 1 second.
    """

    __slots__ = ("_budget", "_events", "_now", "_window")

    def __init__(
        self,
        budget: int,
        window: float = 1.0,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._budget = budget
        self._window = window
        self._events: deque[float] = deque()
        self._now = now

    def allow(self) -> bool:
        now = self._now()
        cutoff = now - self._window
        while self._events and self._events[0] < cutoff:
            self._events.popleft()
        if len(self._events) >= self._budget:
            return False
        self._events.append(now)
        return True


# Serialization helpers ---------------------------------------------------


def _serialize_snapshot(snap: ProbeSnapshot, *, now_ms: int | None = None) -> dict[str, Any]:
    """Project a :class:`ProbeSnapshot` into a JSON-safe dict.

    ``last_sample_age_ms`` is derived only when ``now_ms`` is supplied
    (i.e. for ``get_status``). ``list_probes`` skips it to keep the
    response uniform across probes whose ``last_status_ts_ms`` may be
    ``None``.
    """
    payload: dict[str, Any] = {
        "serial": snap.serial,
        "connection_state": snap.connection_state,
        "session_id": snap.session_id,
        "cook_id": snap.cook_id,
        "last_status_ts_ms": snap.last_status_ts_ms,
        "rssi": snap.rssi,
    }
    if now_ms is not None:
        payload["last_sample_age_ms"] = (
            now_ms - snap.last_status_ts_ms if snap.last_status_ts_ms is not None else None
        )
    return payload


def _exception_to_error_code(exc: BaseException) -> tuple[str, str]:
    """Map a daemon exception to ``(error_code, message)``."""
    if isinstance(exc, ProbeUnknownError):
        return "unknown_probe", str(exc) or "probe not discovered"
    if isinstance(exc, ProbeDisconnectedError):
        return "probe_disconnected", str(exc) or "probe not connected"
    if isinstance(exc, WriteDisabledError):
        return "write_disabled", str(exc) or "writes disabled in config"
    if isinstance(exc, OutOfRangeError):
        return "out_of_range", str(exc)
    if isinstance(exc, DaemonError):
        return "daemon_protocol_error", str(exc) or "daemon error"
    return "daemon_protocol_error", repr(exc)


# Server ------------------------------------------------------------------


@dataclass
class SocketServer:
    """JSON-line RPC server over a Unix socket.

    Construct with a daemon, a repository (for the ``meta`` write), and an
    optional ``socket_path``. Call :meth:`start` to bind + accept; call
    :meth:`stop` for clean shutdown. The PID file is removed on
    :meth:`stop` and on context-manager exit.
    """

    daemon: _DaemonLike
    repository: Any
    socket_path: Path = field(default_factory=default_socket_path)
    pid_file: Path | None = None
    now_ms_fn: Callable[[], int] = field(default=lambda: int(time.time() * 1000))
    # Test seam: override the peer-UID probe.
    peer_creds_fn: Callable[[socket.socket], tuple[int, int | None]] = field(
        default=get_peer_credentials
    )
    # Test seam: override the expected UID (defaults to our own euid).
    expected_uid_fn: Callable[[], int] = field(default=os.geteuid)

    _server: asyncio.base_events.Server | None = field(default=None, init=False)
    _conn_count: int = field(default=0, init=False)
    _conn_count_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _self_check_complete: bool = field(default=False, init=False)
    _stop_event: asyncio.Event = field(init=False)

    def __post_init__(self) -> None:
        self._stop_event = asyncio.Event()
        if self.pid_file is None:
            self.pid_file = default_pid_path(self.socket_path)

    # --- public surface --------------------------------------------------

    @property
    def is_serving(self) -> bool:
        return self._server is not None and self._server.is_serving()

    async def start(self) -> None:
        """Bind the socket and begin accepting connections.

        Steps:

        1. Ensure parent dir at ``0o700``.
        2. Acquire PID file (atomic create, stale reclaim, or refuse).
        3. Reclaim any stale socket file.
        4. ``asyncio.start_unix_server``; chmod the resulting socket to
           ``0o600``.
        5. Record ``meta.socket_protocol_version = 1``.
        6. Run a peer-UID self-check by connecting back to ourselves.
        """
        assert self.pid_file is not None
        _ensure_parent_dir(self.socket_path)

        acquire_pid_file(self.pid_file)

        try:
            await reclaim_stale_socket(self.socket_path)
            self._server = await asyncio.start_unix_server(
                self._handle_connection,
                path=str(self.socket_path),
            )
            try:
                os.chmod(self.socket_path, 0o600)
            except OSError as exc:  # pragma: no cover - defensive
                raise SocketServerError(
                    f"unable to chmod {self.socket_path} to 0o600: {exc}"
                ) from exc

            await self._record_protocol_version()
            await self._run_self_check()
        except BaseException:
            await self._cleanup_on_failure()
            raise

    async def stop(self) -> None:
        """Stop accepting and remove the PID file. Idempotent."""
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

        # Best-effort socket file removal.
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()

        # Only remove our own PID file (don't stomp another process's).
        assert self.pid_file is not None
        existing = _read_pid_file(self.pid_file)
        if existing == os.getpid():
            with contextlib.suppress(FileNotFoundError):
                self.pid_file.unlink()

        self._stop_event.set()

    async def serve_forever(self) -> None:
        """Block until :meth:`stop` is called."""
        await self._stop_event.wait()

    # --- async-context support -------------------------------------------

    async def __aenter__(self) -> SocketServer:
        await self.start()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.stop()

    # --- internals -------------------------------------------------------

    async def _cleanup_on_failure(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()
        # Only unlink our PID file.
        assert self.pid_file is not None
        existing = _read_pid_file(self.pid_file)
        if existing == os.getpid():
            with contextlib.suppress(FileNotFoundError):
                self.pid_file.unlink()

    async def _record_protocol_version(self) -> None:
        """Insert/replace ``meta.socket_protocol_version = 1``.

        Uses the repository's underlying connection — the plan calls this
        out as the only socket-side write to ``meta``. Wrapped in
        ``BEGIN IMMEDIATE`` so it serializes against any other writer.
        """
        repo = self.repository
        # Best-effort: tolerate a stub repository in tests that exposes a
        # ``record_protocol_version`` shortcut.
        record = getattr(repo, "record_protocol_version", None)
        if record is not None:
            await record(SOCKET_PROTOCOL_VERSION)
            return

        conn = getattr(repo, "_conn", None)
        write_lock = getattr(repo, "_write_lock", None)
        if conn is None or write_lock is None:
            # Non-aiosqlite repository (e.g. in-memory test stub). Skip.
            return

        async with write_lock:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                await conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("socket_protocol_version", str(SOCKET_PROTOCOL_VERSION)),
                )
            except Exception:
                await conn.rollback()
                raise
            await conn.commit()

    async def _run_self_check(self) -> None:
        """Verify our own UID is accepted by our own listener.

        If this fails we tear down the server immediately rather than
        leaving a daemon up whose access control is provably broken.
        """
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path)),
                timeout=2.0,
            )
        except (OSError, TimeoutError) as exc:
            raise SocketServerError(f"socket self-check could not connect: {exc}") from exc

        # Send a benign request and read one response. If we get rejected
        # the server will close before we read anything.
        writer.write(b'{"id": 0, "op": "diagnose"}\n')
        try:
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
        except (OSError, TimeoutError) as exc:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            raise SocketServerError(f"socket self-check failed mid-request: {exc}") from exc
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()

        if not line:
            raise PeerUidRejectedError(
                "socket self-check got an empty response — peer-UID enforcement "
                "may be rejecting our own connection"
            )
        self._self_check_complete = True

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Per-connection accept handler."""
        sock = writer.get_extra_info("socket")

        # Peer-UID gate. Reject before consuming any input.
        peer_pid: int | None = None
        try:
            peer_uid, peer_pid = self.peer_creds_fn(sock)
        except OSError as exc:
            _SLOG.warning(
                "peer-uid lookup failed; closing connection",
                error=str(exc),
            )
            await self._close_writer(writer)
            return

        expected_uid = self.expected_uid_fn()
        if peer_uid != expected_uid:
            _SLOG.warning(
                "rejecting cross-uid connection",
                peer_pid=peer_pid,
            )
            await self._close_writer(writer)
            return

        # Concurrent-connection cap. Increment under a lock so the count is
        # accurate even if accepts race.
        async with self._conn_count_lock:
            if self._conn_count >= MAX_CONCURRENT_CONNECTIONS:
                # Send a structured refusal then close. Don't increment
                # the count.
                payload = {
                    "id": None,
                    "ok": False,
                    "error": {
                        "code": "too_many_connections",
                        "message": (
                            f"daemon already serving {MAX_CONCURRENT_CONNECTIONS} connections"
                        ),
                    },
                }
                with contextlib.suppress(Exception):
                    writer.write((json.dumps(payload) + "\n").encode("utf-8"))
                    await writer.drain()
                await self._close_writer(writer)
                return
            self._conn_count += 1

        try:
            await self._serve_connection(reader, writer, peer_pid=peer_pid)
        finally:
            async with self._conn_count_lock:
                self._conn_count -= 1
            await self._close_writer(writer)

    async def _serve_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        peer_pid: int | None,
    ) -> None:
        limiter = _SlidingWindowLimiter(RATE_LIMIT_PER_SECOND)
        consecutive_parse_errors = 0

        while True:
            try:
                line = await reader.readuntil(b"\n")
            except asyncio.IncompleteReadError:
                # Peer closed cleanly (or mid-line). Done.
                return
            except asyncio.LimitOverrunError:
                # Line exceeds 64 KB. Drain the offending line, send a
                # structured error, and KEEP the connection open.
                await self._drain_oversized(reader)
                response = {
                    "id": None,
                    "ok": False,
                    "error": {
                        "code": "request_too_large",
                        "message": (f"request line exceeds {MAX_LINE_BYTES} bytes"),
                    },
                }
                if not await self._send_response(writer, response):
                    return
                # Oversize is not a parse error per se — it's the peer
                # being naughty. Reset the parse-error counter so a single
                # bad-then-good pattern doesn't get penalized.
                consecutive_parse_errors = 0
                continue
            except (ConnectionResetError, BrokenPipeError):
                return

            if not line:
                return

            # Parse.
            request_id: Any = None
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("request must be a JSON object")
                request_id = request.get("id")
                op = request.get("op")
                args = request.get("args") or {}
                if not isinstance(op, str) or op not in _VALID_OPS:
                    raise ValueError(f"unknown op: {op!r}")
                if not isinstance(args, dict):
                    raise ValueError("args must be an object")
            except (json.JSONDecodeError, ValueError) as exc:
                consecutive_parse_errors += 1
                response = {
                    "id": request_id,
                    "ok": False,
                    "error": {
                        "code": "daemon_protocol_error",
                        "message": str(exc),
                    },
                }
                if not await self._send_response(writer, response):
                    return
                if consecutive_parse_errors >= MAX_CONSECUTIVE_PARSE_ERRORS:
                    _SLOG.warning(
                        "closing connection after consecutive parse errors",
                        peer_pid=peer_pid,
                        consecutive=consecutive_parse_errors,
                    )
                    return
                continue

            consecutive_parse_errors = 0

            # Rate limit.
            if not limiter.allow():
                response = {
                    "id": request_id,
                    "ok": False,
                    "error": {
                        "code": "rate_limited",
                        "message": (
                            f"per-connection rate limit ({RATE_LIMIT_PER_SECOND}/s) exceeded"
                        ),
                    },
                }
                if not await self._send_response(writer, response):
                    return
                continue

            # Dispatch with request_id bound to structlog context.
            structlog.contextvars.bind_contextvars(request_id=request_id)
            try:
                response = await self._dispatch(op, args, request_id)
            finally:
                structlog.contextvars.unbind_contextvars("request_id")

            if not await self._send_response(writer, response):
                return

    async def _drain_oversized(self, reader: asyncio.StreamReader) -> None:
        """Drain the rest of an oversized line so the next read starts clean."""
        # readuntil raised LimitOverrunError while ``buffer_size`` already
        # held > limit bytes. We need to drop bytes until we hit '\n' or
        # the peer disconnects. Cap the drain to avoid a malicious peer
        # streaming forever.
        remaining = MAX_LINE_BYTES * 4
        while remaining > 0:
            try:
                chunk = await reader.read(min(4096, remaining))
            except (ConnectionResetError, BrokenPipeError):
                return
            if not chunk:
                return
            if b"\n" in chunk:
                return
            remaining -= len(chunk)

    async def _send_response(self, writer: asyncio.StreamWriter, payload: dict[str, Any]) -> bool:
        """Send one JSON-line response. Returns False if the peer hung up."""
        try:
            writer.write((json.dumps(payload) + "\n").encode("utf-8"))
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            return False
        return True

    async def _close_writer(self, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()

    # --- dispatch --------------------------------------------------------

    async def _dispatch(
        self,
        op: str,
        args: dict[str, Any],
        request_id: Any,
    ) -> dict[str, Any]:
        try:
            handler = _OP_HANDLERS[op]
        except KeyError:  # pragma: no cover - guarded above
            return _err(request_id, "daemon_protocol_error", f"unknown op {op!r}")
        try:
            data = await handler(self, args)
        except Exception as exc:
            code, message = _exception_to_error_code(exc)
            _SLOG.info(
                "op error",
                op=op,
                code=code,
                error=message,
            )
            return _err(request_id, code, message)
        return {"id": request_id, "ok": True, "data": data}


def _err(request_id: Any, code: str, message: str) -> dict[str, Any]:
    return {
        "id": request_id,
        "ok": False,
        "error": {"code": code, "message": message},
    }


# Op handlers -------------------------------------------------------------


async def _op_list_probes(server: SocketServer, _args: dict[str, Any]) -> dict[str, Any]:
    snaps = await server.daemon.list_probes()
    return {
        "probes": [_serialize_snapshot(s) for s in snaps],
    }


async def _op_get_status(server: SocketServer, args: dict[str, Any]) -> dict[str, Any]:
    serial = _require_str(args, "probe_serial")
    snap = await server.daemon.get_status(serial)
    return _serialize_snapshot(snap, now_ms=server.now_ms_fn())


async def _op_set_target(server: SocketServer, args: dict[str, Any]) -> dict[str, Any]:
    serial = _require_str(args, "probe_serial")
    temp_c = _require_float(args, "temp_c")
    await server.daemon.set_target(serial, temp_c)
    return {"ok": True}


async def _op_set_alarms(server: SocketServer, args: dict[str, Any]) -> dict[str, Any]:
    serial = _require_str(args, "probe_serial")
    # The daemon's ``set_alarms`` takes an optional alarms tuple. Per the
    # implementing instructions: omit alarm-tuple support if the public
    # daemon API doesn't take low/high directly. We pass through nothing,
    # which exercises the write path and the "denied" / audit branches.
    await server.daemon.set_alarms(serial)
    return {"ok": True}


async def _op_reset_cook(server: SocketServer, args: dict[str, Any]) -> dict[str, Any]:
    serial = _require_str(args, "probe_serial")
    await server.daemon.reset_cook(serial)
    return {"ok": True}


async def _op_diagnose(server: SocketServer, _args: dict[str, Any]) -> dict[str, Any]:
    return await server.daemon.diagnose_stats()


_OpHandler = Callable[[SocketServer, dict[str, Any]], Awaitable[dict[str, Any]]]

_OP_HANDLERS: dict[str, _OpHandler] = {
    "list_probes": _op_list_probes,
    "get_status": _op_get_status,
    "set_target": _op_set_target,
    "set_alarms": _op_set_alarms,
    "reset_cook": _op_reset_cook,
    "diagnose": _op_diagnose,
}


# Arg validation ----------------------------------------------------------


class _BadArgError(DaemonError):
    """Raised by the arg coercers when an argument is missing or wrong-typed.

    Inherits :class:`DaemonError` so it surfaces as ``daemon_protocol_error``
    in the response.
    """


def _require_str(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value:
        raise _BadArgError(f"args.{key} must be a non-empty string")
    return value


def _require_float(args: dict[str, Any], key: str) -> float:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _BadArgError(f"args.{key} must be a number")
    return float(value)


# Daemon usage helper -----------------------------------------------------


async def run_socket_server(
    daemon: Daemon,
    repository: Any,
    *,
    socket_path: Path | None = None,
) -> None:
    """Convenience: start, serve until daemon stops, then clean up.

    The CLI entry point (U7) wires this alongside ``daemon.run()``.
    """
    server = SocketServer(
        daemon=daemon,
        repository=repository,
        socket_path=socket_path or default_socket_path(),
    )
    async with server:
        await server.serve_forever()


__all__ = [
    "MAX_CONCURRENT_CONNECTIONS",
    "MAX_CONSECUTIVE_PARSE_ERRORS",
    "MAX_LINE_BYTES",
    "RATE_LIMIT_PER_SECOND",
    "SOCKET_PROTOCOL_VERSION",
    "DaemonAlreadyRunningError",
    "PeerUidRejectedError",
    "SocketServer",
    "SocketServerError",
    "acquire_pid_file",
    "default_pid_path",
    "default_socket_path",
    "get_peer_credentials",
    "reclaim_stale_socket",
    "run_socket_server",
]
