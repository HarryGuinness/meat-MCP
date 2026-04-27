"""MCP stdio server + daemon socket client (U6).

The MCP server is the user-facing surface that Claude Desktop / Claude
Code spawns over stdio. It speaks the JSON-line protocol frozen by U9
(:mod:`meat_mcp.daemon.socket_server`) from the other side, which is
what :class:`DaemonSocketClient` provides.

Public surface:

- :class:`MeatMCPServer` — composed FastMCP server with six tools wired
  to a :class:`DaemonSocketClient`. Construct via :func:`build_server`
  and call :meth:`MeatMCPServer.run_stdio` from the CLI.
- :class:`DaemonSocketClient` — async JSON-line client over the daemon
  socket. Bounded startup wait on first connect; per-call timeouts;
  one-shot in-session retry; structured error taxonomy.
- The error classes (:class:`DaemonUnreachableError`,
  :class:`DaemonTimeoutError`, :class:`RemoteError`,
  :class:`RpcProtocolError`) are also re-exported so the CLI / tests
  can pattern-match them without reaching into the submodule.
- The Pydantic I/O models (:class:`ProbeInfo`, :class:`ProbeSnapshot`,
  :class:`WriteResult`, :class:`DiagnoseReport`) are exposed for
  documentation generators and JSON-Schema snapshot tests.
"""

from __future__ import annotations

from meat_mcp.mcp_server.client import (
    DEFAULT_READ_TIMEOUT_SECONDS,
    DEFAULT_STARTUP_WAIT_SECONDS,
    DEFAULT_WRITE_TIMEOUT_SECONDS,
    DaemonClientError,
    DaemonSocketClient,
    DaemonTimeoutError,
    DaemonUnreachableError,
    RemoteError,
    RpcProtocolError,
)
from meat_mcp.mcp_server.server import (
    DAEMON_UNREACHABLE_HINT,
    SET_ALARMS_MAX_C,
    SET_ALARMS_MIN_C,
    SET_TARGET_MAX_C,
    SET_TARGET_MIN_C,
    DiagnoseReport,
    MeatMCPServer,
    ProbeInfo,
    ProbeSnapshot,
    WriteResult,
    build_server,
)

__all__ = [
    "DAEMON_UNREACHABLE_HINT",
    "DEFAULT_READ_TIMEOUT_SECONDS",
    "DEFAULT_STARTUP_WAIT_SECONDS",
    "DEFAULT_WRITE_TIMEOUT_SECONDS",
    "SET_ALARMS_MAX_C",
    "SET_ALARMS_MIN_C",
    "SET_TARGET_MAX_C",
    "SET_TARGET_MIN_C",
    "DaemonClientError",
    "DaemonSocketClient",
    "DaemonTimeoutError",
    "DaemonUnreachableError",
    "DiagnoseReport",
    "MeatMCPServer",
    "ProbeInfo",
    "ProbeSnapshot",
    "RemoteError",
    "RpcProtocolError",
    "WriteResult",
    "build_server",
]
