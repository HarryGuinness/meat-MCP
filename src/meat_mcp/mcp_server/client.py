"""JSON-line client over the daemon's Unix socket (the U6 side of U9).

This module is the MCP-side counterpart of
:mod:`meat_mcp.daemon.socket_server`. The daemon owns the wire format;
this client speaks it from the other side, with the same JSON-line
framing, ``id`` correlation, and error-code taxonomy.

Why a class rather than ad-hoc functions
----------------------------------------

The MCP server starts BEFORE the daemon in real deployments — Claude
Desktop / Claude Code spawns the stdio MCP server on demand, while the
daemon is launched (or supposed to be launched) by the user via
``meat-mcp daemon`` or the LaunchAgent / systemd unit. We therefore
need a **bounded startup wait** on first connect so that "MCP starts
slightly before daemon" doesn't surface as an immediate hard failure
to Claude.

After the first successful connect, subsequent in-session failures
fail fast — one quiet retry on ``BrokenPipeError`` /
``ConnectionResetError``, then surface as :class:`DaemonUnreachableError`
so Claude can tell the user to investigate.

Per-call timeouts are set per-op-type:

- 5 seconds for read tools (``list_probes``, ``get_status``, ``diagnose``).
- 15 seconds for write tools (``set_target``, ``set_alarms``,
  ``reset_cook``).

Read timeouts are tight because the daemon serves snapshots from
in-memory state (R6); write timeouts are looser because they go through
the GATT write path.

Cross-process trace stitching
-----------------------------

Every call binds ``request_id`` to structlog's contextvars for the
duration of the call. The daemon-side socket server (U9) does the same
on its side, so client-emitted and server-emitted log records for one
RPC share an identifier that operators can grep for.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import time
from pathlib import Path
from types import TracebackType
from typing import Any

import structlog

from meat_mcp.daemon.socket_server import default_socket_path

_SLOG = structlog.get_logger(__name__)

#: Default ceiling for the bounded startup wait in seconds. Override via
#: the ``MEAT_MCP_STARTUP_WAIT_SECONDS`` env var when needed (tests use
#: a low value to keep the suite fast).
DEFAULT_STARTUP_WAIT_SECONDS = 10.0

#: Backoff between connect attempts during the startup wait.
STARTUP_BACKOFF_SECONDS = 0.25

#: Default per-call timeout for read tools.
DEFAULT_READ_TIMEOUT_SECONDS = 5.0

#: Default per-call timeout for write tools.
DEFAULT_WRITE_TIMEOUT_SECONDS = 15.0

#: Read tools — fast snapshot reads off the daemon's in-memory state.
READ_OPS: frozenset[str] = frozenset({"list_probes", "get_status", "diagnose"})

#: Write tools — go through GATT or trigger cook segmentation; looser timeout.
WRITE_OPS: frozenset[str] = frozenset({"set_target", "set_alarms", "reset_cook"})


# Errors -------------------------------------------------------------------


class DaemonClientError(Exception):
    """Base class for daemon-client failures.

    Tools catch this base when they want to map any client-side failure
    to a structured MCP tool error; specific failure modes are subclasses
    so callers can disambiguate.
    """


class DaemonUnreachableError(DaemonClientError):
    """The daemon socket cannot be reached.

    Carries the socket path and the elapsed-seconds spent retrying so
    the surfacing tool error can recommend ``meat-mcp daemon`` and tell
    the user what was tried. Raised on initial-connect-exhaustion and on
    a second consecutive in-session connection failure.
    """

    def __init__(self, socket_path: Path, elapsed_seconds: float, reason: str) -> None:
        self.socket_path = socket_path
        self.elapsed_seconds = elapsed_seconds
        self.reason = reason
        super().__init__(
            f"daemon socket {socket_path} unreachable after {elapsed_seconds:.2f}s: {reason}"
        )


class DaemonTimeoutError(DaemonClientError):
    """The daemon accepted the request but didn't reply within the per-call deadline.

    Distinct from :class:`DaemonUnreachableError` because the socket is
    fine — the daemon is wedged or computing. Surfaces as a different
    MCP error code so users can tell "daemon down" from "daemon stuck".
    """

    def __init__(self, op: str, timeout_seconds: float) -> None:
        self.op = op
        self.timeout_seconds = timeout_seconds
        super().__init__(
            f"timeout waiting for daemon response to op={op!r} after {timeout_seconds}s"
        )


class RpcProtocolError(DaemonClientError):
    """The daemon returned a malformed or unexpected response.

    Includes mismatched ``id`` (which would silently corrupt request
    correlation if we just ignored it), missing ``ok`` field, or an
    unparseable JSON payload.
    """


class RemoteError(DaemonClientError):
    """The daemon returned a structured error (``ok: false``).

    The daemon's error-code taxonomy is documented in U9's
    ``_exception_to_error_code``. We re-surface ``code`` and ``message``
    verbatim so MCP-tool error mapping can interpret them and so Claude
    sees the original error name (e.g. ``write_disabled``,
    ``rate_limited``).
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


# Helpers ------------------------------------------------------------------


def _startup_wait_seconds() -> float:
    """Resolve the configured startup-wait ceiling.

    ``MEAT_MCP_STARTUP_WAIT_SECONDS`` is the documented override knob —
    tests set it via ``monkeypatch.setenv`` to keep wall-clock cost low.
    Bad values fall back to the default rather than crashing the server.
    """
    raw = os.environ.get("MEAT_MCP_STARTUP_WAIT_SECONDS")
    if raw is None:
        return DEFAULT_STARTUP_WAIT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_STARTUP_WAIT_SECONDS
    if value <= 0:
        return DEFAULT_STARTUP_WAIT_SECONDS
    return value


# Client -------------------------------------------------------------------


class DaemonSocketClient:
    """Async JSON-line client over the daemon's Unix socket.

    Use as an async context manager so the connection is closed
    deterministically when the MCP server shuts down. The client is
    designed to be **constructed unconnected** (lifespan creates it) and
    to **connect lazily** on the first :meth:`call` — that means a
    missing daemon surfaces as a structured tool error, not as a server
    crash at startup.
    """

    def __init__(
        self,
        socket_path: Path | None = None,
        *,
        startup_wait_seconds: float | None = None,
        read_timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS,
        write_timeout_seconds: float = DEFAULT_WRITE_TIMEOUT_SECONDS,
    ) -> None:
        self.socket_path = socket_path or default_socket_path()
        self._startup_wait_override = startup_wait_seconds
        self._read_timeout = read_timeout_seconds
        self._write_timeout = write_timeout_seconds

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._connected_once = False
        self._id_counter = itertools.count(1)
        self._lock = asyncio.Lock()

    # --- async-context support -------------------------------------------

    async def __aenter__(self) -> DaemonSocketClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the underlying stream if it's open. Idempotent."""
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    # --- public surface --------------------------------------------------

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def call(self, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one JSON-line request and return the parsed response data.

        The semantics are:

        - On the first call ever, retry connect for up to
          ``startup_wait_seconds`` (env-overridable). After that, retries
          are not attempted on connect failure — one in-session
          ``BrokenPipeError`` / ``ConnectionResetError`` is tolerated and
          retried, beyond that we raise :class:`DaemonUnreachableError`.
        - The per-call timeout is 5s for read ops, 15s for write ops.
        - On ``ok: false`` the daemon's structured error is re-raised as
          :class:`RemoteError(code, message)` so tool layers can map.

        The returned ``dict`` is the response's ``data`` field (or the
        whole response when ``data`` is absent — some ops return a bare
        ``ok`` confirmation).
        """
        timeout = self._write_timeout if op in WRITE_OPS else self._read_timeout
        request_id = next(self._id_counter)
        # Bind request_id to structlog so any log records emitted under
        # this call (including from the daemon-server-side log records
        # captured via the same JSON line) can be stitched.
        token = structlog.contextvars.bind_contextvars(request_id=request_id)
        try:
            return await self._call_with_retry(op, args or {}, request_id, timeout)
        finally:
            # ``bind_contextvars`` returns a mapping of token-per-name; in
            # newer structlog versions an unbind is the supported teardown.
            del token  # silence unused
            structlog.contextvars.unbind_contextvars("request_id")

    # --- internals -------------------------------------------------------

    async def _call_with_retry(
        self,
        op: str,
        args: dict[str, Any],
        request_id: int,
        timeout: float,
    ) -> dict[str, Any]:
        """Run :meth:`_call_once` with one in-session retry on disconnect.

        The lock serialises calls on a single client instance. JSON-line
        framing only correlates one request at a time per connection; the
        daemon's ``id`` echoing means we *could* multiplex, but the cost
        of a tiny lock to make the failure model trivial is paid happily.
        """
        async with self._lock:
            await self._ensure_connected(op)
            try:
                return await self._call_once(op, args, request_id, timeout)
            except (BrokenPipeError, ConnectionResetError, asyncio.IncompleteReadError):
                # In-session disconnect: close, reconnect once (no startup
                # wait — daemon was here a moment ago), retry the call.
                await self._close_locked()
                try:
                    await self._connect_once_no_wait()
                except (OSError, ConnectionRefusedError) as exc:
                    raise DaemonUnreachableError(
                        self.socket_path,
                        elapsed_seconds=0.0,
                        reason=f"reconnect after in-session disconnect failed: {exc}",
                    ) from exc

                try:
                    return await self._call_once(op, args, request_id, timeout)
                except (BrokenPipeError, ConnectionResetError, asyncio.IncompleteReadError) as exc:
                    await self._close_locked()
                    raise DaemonUnreachableError(
                        self.socket_path,
                        elapsed_seconds=0.0,
                        reason=f"second in-session disconnect: {exc}",
                    ) from exc

    async def _ensure_connected(self, op: str) -> None:
        """Ensure the underlying stream is open, with bounded startup wait on first connect."""
        if self.is_connected:
            return

        if not self._connected_once:
            await self._connect_with_startup_wait(op)
            self._connected_once = True
            return

        # Already connected once before this session, but the writer is
        # gone (closed by us or remote). Try a single immediate reconnect.
        try:
            await self._connect_once_no_wait()
        except (OSError, ConnectionRefusedError) as exc:
            raise DaemonUnreachableError(
                self.socket_path,
                elapsed_seconds=0.0,
                reason=f"reconnect failed: {exc}",
            ) from exc

    async def _connect_once_no_wait(self) -> None:
        """One-shot connect attempt with no retry. Raises ``OSError`` family on failure."""
        reader, writer = await asyncio.open_unix_connection(str(self.socket_path))
        self._reader = reader
        self._writer = writer

    async def _connect_with_startup_wait(self, op: str) -> None:
        """Retry connect until the configured ceiling, then raise.

        The plan calls out: this only applies to the very first call. The
        ceiling is generous (10s default) because in real deployments
        Claude Desktop spawns the MCP server slightly before the user has
        clicked the daemon's launch icon — but it's bounded so a missing
        daemon never hangs the conversation.
        """
        ceiling = self._startup_wait_override
        if ceiling is None:
            ceiling = _startup_wait_seconds()

        deadline = time.monotonic() + ceiling
        last_error: BaseException | None = None
        attempts = 0
        while True:
            attempts += 1
            try:
                await self._connect_once_no_wait()
                return
            except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
                last_error = exc
                now = time.monotonic()
                if now >= deadline:
                    elapsed = ceiling - max(deadline - time.monotonic(), 0.0)
                    raise DaemonUnreachableError(
                        self.socket_path,
                        elapsed_seconds=elapsed,
                        reason=(
                            f"first-connect for op={op!r} failed after {attempts} attempts: "
                            f"{type(exc).__name__}: {exc}"
                        ),
                    ) from last_error
                # Cap the sleep so we don't overshoot the deadline.
                remaining = deadline - now
                await asyncio.sleep(min(STARTUP_BACKOFF_SECONDS, max(remaining, 0.001)))

    async def _close_locked(self) -> None:
        """Close the writer and clear the reader. Caller holds the lock."""
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def _call_once(
        self,
        op: str,
        args: dict[str, Any],
        request_id: int,
        timeout: float,
    ) -> dict[str, Any]:
        """Send one request and read one response on the current stream.

        Caller is responsible for holding the lock and ensuring connection.
        Raises:
        - ``BrokenPipeError`` / ``ConnectionResetError`` / ``asyncio.IncompleteReadError``
          on stream-level failure (the retry loop catches these).
        - :class:`DaemonTimeoutError` if the response doesn't arrive in time.
        - :class:`RpcProtocolError` on framing / id-mismatch failures.
        - :class:`RemoteError` on a structured ``ok: false`` response.
        """
        assert self._reader is not None
        assert self._writer is not None

        payload: dict[str, Any] = {"id": request_id, "op": op, "args": args}
        line = (json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        self._writer.write(line)
        try:
            await self._writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            raise

        try:
            raw = await asyncio.wait_for(self._reader.readline(), timeout=timeout)
        except TimeoutError as exc:
            raise DaemonTimeoutError(op, timeout) from exc

        if not raw:
            # Peer closed before sending a line.
            raise asyncio.IncompleteReadError(b"", None)

        try:
            response = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RpcProtocolError(f"daemon returned non-JSON line: {exc}") from exc
        if not isinstance(response, dict):
            raise RpcProtocolError(
                f"daemon returned non-object response: {type(response).__name__}"
            )

        rid = response.get("id")
        if rid != request_id:
            raise RpcProtocolError(f"response id mismatch: expected {request_id}, got {rid!r}")
        ok = response.get("ok")
        if ok is True:
            data = response.get("data")
            if data is None:
                # Some ops return a bare ack (e.g. ``set_target`` returns
                # ``{"ok": True}`` from the daemon). Surface as an empty dict.
                return {}
            if not isinstance(data, dict):
                raise RpcProtocolError(
                    f"daemon data field must be an object, got {type(data).__name__}"
                )
            return data
        if ok is False:
            err = response.get("error") or {}
            if not isinstance(err, dict):
                raise RpcProtocolError(
                    f"daemon error field must be an object, got {type(err).__name__}"
                )
            code = err.get("code") or "daemon_protocol_error"
            message = err.get("message") or ""
            raise RemoteError(str(code), str(message))

        raise RpcProtocolError(f"daemon response missing 'ok' field: {response!r}")


__all__ = [
    "DEFAULT_READ_TIMEOUT_SECONDS",
    "DEFAULT_STARTUP_WAIT_SECONDS",
    "DEFAULT_WRITE_TIMEOUT_SECONDS",
    "READ_OPS",
    "STARTUP_BACKOFF_SECONDS",
    "WRITE_OPS",
    "DaemonClientError",
    "DaemonSocketClient",
    "DaemonTimeoutError",
    "DaemonUnreachableError",
    "RemoteError",
    "RpcProtocolError",
]
