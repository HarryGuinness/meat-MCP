"""BLE daemon: scanner, per-probe supervisor, cook segmenter, sample pipeline.

Public surface:

- :class:`Daemon` — the long-running asyncio service. Construct with a
  :class:`Repository` + :class:`DaemonConfig`, then call :meth:`Daemon.run`.
- :class:`DaemonConfig` — runtime configuration with hot-reloadable +
  restart-only field categorization (per :data:`HOT_RELOADABLE_FIELDS` and
  :data:`RESTART_ONLY_FIELDS`).
- :class:`EventDispatcher` — Protocol the daemon uses to forward persisted
  events to notification adapters (U5 plugs in the real implementation).
- :class:`NullDispatcher` — default no-op dispatcher used in v0.1 + tests.
- :class:`CombustionScanner` — :class:`BleakScanner` adapter filtered on
  vendor ``0x09C7``.
- :class:`ProbeSupervisor` — per-probe connect/notify/reconnect loop using
  ``bleak-retry-connector`` ``establish_connection``.
- :class:`CookSegmenter` — state machine turning Probe Status notifications
  into ``cook_id`` boundaries + milestone/alarm events.
- :class:`SamplePipeline` — bounded ``asyncio.Queue`` between supervisors
  and the SQLite persister.

The daemon owns BLE + SQLite + (later) the notification dispatcher. The
MCP server (U6) and Unix socket server (U9) attach to the daemon's
in-process async API surface.
"""

from __future__ import annotations

from meat_mcp.daemon.cook_segmenter import (
    ACTIVE_STATES,
    DEFAULT_MILESTONES_MINUTES,
    DEFAULT_NOT_INSERTED_CLOSE_SECONDS,
    CookSegmenter,
    CookSegmenterDecision,
)
from meat_mcp.daemon.probe_supervisor import (
    PROBE_STATUS_CHAR_UUID,
    UART_REQUEST_CHAR_UUID,
    UART_RESPONSE_CHAR_UUID,
    ProbeSupervisor,
    SupervisorState,
)
from meat_mcp.daemon.sample_pipeline import (
    DEFAULT_QUEUE_MAXSIZE,
    EventDispatcher,
    NullDispatcher,
    SampleEnvelope,
    SamplePipeline,
)
from meat_mcp.daemon.scanner import (
    VENDOR_ID_COMBUSTION,
    CombustionScanner,
    ProbeDiscovery,
)
from meat_mcp.daemon.service import (
    HOT_RELOADABLE_FIELDS,
    RESTART_ONLY_FIELDS,
    Daemon,
    DaemonConfig,
    DaemonError,
    ProbeDisconnectedError,
    ProbeSnapshot,
    ProbeUnknownError,
    WriteDisabledError,
)
from meat_mcp.daemon.socket_server import (
    SOCKET_PROTOCOL_VERSION,
    DaemonAlreadyRunningError,
    PeerUidRejectedError,
    SocketServer,
    SocketServerError,
    default_pid_path,
    default_socket_path,
)

__all__ = [
    "ACTIVE_STATES",
    "DEFAULT_MILESTONES_MINUTES",
    "DEFAULT_NOT_INSERTED_CLOSE_SECONDS",
    "DEFAULT_QUEUE_MAXSIZE",
    "HOT_RELOADABLE_FIELDS",
    "PROBE_STATUS_CHAR_UUID",
    "RESTART_ONLY_FIELDS",
    "SOCKET_PROTOCOL_VERSION",
    "UART_REQUEST_CHAR_UUID",
    "UART_RESPONSE_CHAR_UUID",
    "VENDOR_ID_COMBUSTION",
    "CombustionScanner",
    "CookSegmenter",
    "CookSegmenterDecision",
    "Daemon",
    "DaemonAlreadyRunningError",
    "DaemonConfig",
    "DaemonError",
    "EventDispatcher",
    "NullDispatcher",
    "PeerUidRejectedError",
    "ProbeDisconnectedError",
    "ProbeDiscovery",
    "ProbeSnapshot",
    "ProbeSupervisor",
    "ProbeUnknownError",
    "SampleEnvelope",
    "SamplePipeline",
    "SocketServer",
    "SocketServerError",
    "SupervisorState",
    "WriteDisabledError",
    "default_pid_path",
    "default_socket_path",
]
