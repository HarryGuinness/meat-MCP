"""Per-probe BLE supervisor: connect, subscribe, parse, reconnect.

One :class:`ProbeSupervisor` task per discovered probe. It owns the GATT
connection lifecycle:

1. Acquire the module-level connect lock (BlueZ races during parallel
   connects; canonical pattern).
2. Call ``establish_connection`` from ``bleak-retry-connector`` with
   ``max_attempts=6``, ``use_services_cache=True``,
   ``BleakClientWithServiceCache``, and a ``disconnected_callback`` that
   sets an :class:`asyncio.Event`.
3. Read ``session_id`` once via UART opcode ``0x03``.
4. Subscribe to Probe Status notifications.
5. Wait on the disconnected event or the supervisor's stop event.
6. On disconnect, backoff + retry until ``max_attempts`` exhausted, then
   surface ``connection_state = "advertisement_only"``.

GATT-when-active policy
-----------------------

The supervisor holds a GATT connection only when ``PredictionState`` is in
:data:`ACTIVE_STATES_FOR_GATT`. After the probe spends >5 minutes in
``ProbeNotInserted`` (configurable), the supervisor disconnects to save
probe battery; the scanner keeps consuming advertisements, and the
supervisor reconnects when ANY of:

- advertised T1 rises above 35°C, or
- advertised virtual ambient > 40°C AND ambient > virtual core (heat
  detection rule), or
- a 60-second polling fallback.

The reconnect-from-advertisement trigger lives on the daemon (which sees
adverts via the scanner); the supervisor just exposes
:meth:`request_reconnect` for the daemon to call.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast

from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)

from meat_mcp.ble import (
    PredictionState,
    ProbeStatus,
    UartFrame,
    decode_frame,
    encode_read_session_information,
    parse_probe_status,
)
from meat_mcp.daemon.cook_segmenter import ACTIVE_STATES

_LOG = logging.getLogger(__name__)

# Connect serialization across all supervisors. BlueZ contention is the
# documented reason; macOS is happier but the lock is still cheap.
_CONNECT_LOCK = asyncio.Lock()

# UUIDs from the Combustion probe-direct service.
PROBE_STATUS_CHAR_UUID = "00000101-CAAB-3792-3D44-97AE51C1407A"
UART_REQUEST_CHAR_UUID = "00000102-CAAB-3792-3D44-97AE51C1407A"
UART_RESPONSE_CHAR_UUID = "00000103-CAAB-3792-3D44-97AE51C1407A"

DEFAULT_MAX_ATTEMPTS = 6
DEFAULT_BACKOFF_BASE = 2.0
DEFAULT_BACKOFF_CAP = 60.0
DEFAULT_NOT_INSERTED_DROP_SECONDS = 300


# Status callback signature: (probe_serial, ProbeStatus, session_id, ts_ms).
StatusCallback = Callable[[str, ProbeStatus, int, int], Awaitable[None]]


@dataclass
class SupervisorState:
    """Externally-readable state for a probe supervisor (used by Daemon)."""

    probe_serial: str
    connection_state: str = (
        "discovered"  # discovered|connecting|connected|advertisement_only|stopped
    )
    last_session_id: int | None = None
    last_prediction_state: PredictionState | None = None
    last_status_ts_ms: int | None = None
    not_inserted_since_ms: int | None = None
    failed_attempts: int = 0


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter, capped at 60s."""
    base = min(DEFAULT_BACKOFF_BASE ** max(0, attempt), DEFAULT_BACKOFF_CAP)
    return base + random.uniform(0, base / 4)


@dataclass
class ProbeSupervisor:
    """Long-running task that owns one probe's GATT connection.

    Constructor arguments are explicit so this is easy to unit-test with
    fake clients. ``client_factory`` defaults to
    ``BleakClientWithServiceCache`` — tests substitute their own.
    """

    probe_serial: str
    device: BLEDevice
    on_status: StatusCallback
    now_ms_fn: Callable[[], int]
    client_factory: type = BleakClientWithServiceCache
    establish_connection_fn: Callable[..., Any] = establish_connection
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    not_inserted_drop_seconds: int = DEFAULT_NOT_INSERTED_DROP_SECONDS
    state: SupervisorState = field(init=False)

    # Runtime fields populated when running.
    _client: Any = field(default=None, init=False)
    _disconnected: asyncio.Event = field(init=False)
    _stop: asyncio.Event = field(init=False)
    _reconnect_request: asyncio.Event = field(init=False)
    _task: asyncio.Task[None] | None = field(default=None, init=False)
    _uart_response: asyncio.Queue[bytes] = field(init=False)

    def __post_init__(self) -> None:
        self.state = SupervisorState(probe_serial=self.probe_serial)
        self._disconnected = asyncio.Event()
        self._stop = asyncio.Event()
        self._reconnect_request = asyncio.Event()
        self._uart_response = asyncio.Queue(maxsize=8)

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name=f"probe-supervisor-{self.probe_serial}")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        await self._safe_disconnect()
        self.state.connection_state = "stopped"

    def update_device(self, device: BLEDevice) -> None:
        """Refresh the cached BLEDevice on rediscovery."""
        self.device = device

    def request_reconnect(self) -> None:
        """Trigger an immediate reconnect attempt (e.g. from advert heuristic)."""
        self._reconnect_request.set()

    @property
    def is_connected(self) -> bool:
        return (
            self._client is not None
            and getattr(self._client, "is_connected", False)
            and self.state.connection_state == "connected"
        )

    async def _safe_disconnect(self) -> None:
        client = self._client
        if client is None:
            return
        self._client = None
        try:
            disc = client.disconnect()
            if asyncio.iscoroutine(disc):
                await disc
        except Exception:  # pragma: no cover - defensive on shutdown
            _LOG.debug("error during disconnect (ignored)", exc_info=True)

    def _on_disconnected(self, _client: Any) -> None:
        self._disconnected.set()

    async def _on_uart_notification(self, _sender: Any, data: bytearray) -> None:
        with contextlib.suppress(asyncio.QueueFull):  # pragma: no cover - racey edge
            self._uart_response.put_nowait(bytes(data))

    async def _on_probe_status_notification(self, _sender: Any, data: bytearray) -> None:
        try:
            status = parse_probe_status(bytes(data))
        except Exception as exc:
            _LOG.warning("probe %s: failed to parse status: %s", self.probe_serial, exc)
            return

        ts = self.now_ms_fn()
        self.state.last_prediction_state = status.prediction.state
        self.state.last_status_ts_ms = ts

        # Track contiguous time in ProbeNotInserted for the GATT-drop policy.
        if status.prediction.state == PredictionState.PROBE_NOT_INSERTED:
            if self.state.not_inserted_since_ms is None:
                self.state.not_inserted_since_ms = ts
        else:
            self.state.not_inserted_since_ms = None

        session_id = self.state.last_session_id or 0
        try:
            await self.on_status(self.probe_serial, status, session_id, ts)
        except Exception:  # pragma: no cover - safety net
            _LOG.exception("status callback failed for probe %s", self.probe_serial)

    async def write_uart(self, frame: bytes, *, timeout: float = 5.0) -> UartFrame:
        """Write a UART command frame and await the response.

        Raises :class:`RuntimeError` if no GATT connection is up,
        :class:`TimeoutError` if no response arrives within ``timeout``.
        """
        if not self.is_connected or self._client is None:
            raise RuntimeError(f"probe {self.probe_serial} is not GATT-connected")

        # Drain any stale responses.
        while not self._uart_response.empty():
            self._uart_response.get_nowait()

        await self._client.write_gatt_char(UART_REQUEST_CHAR_UUID, frame, response=False)
        raw = await asyncio.wait_for(self._uart_response.get(), timeout=timeout)
        return decode_frame(raw)

    async def read_session_information(self, *, timeout: float = 5.0) -> int:
        """Read the probe's current 32-bit ``session_id`` over UART.

        The response payload is ``[session_id (4) | sample_period (2)]`` per
        the Combustion spec; we return the session_id.
        """
        frame = encode_read_session_information()
        response = await self.write_uart(frame, timeout=timeout)
        if len(response.payload) < 4:
            raise RuntimeError(
                f"probe {self.probe_serial}: short session-info response "
                f"({len(response.payload)} bytes)"
            )
        return int.from_bytes(response.payload[:4], "little")

    def should_drop_gatt(self, *, now_ms: int) -> bool:
        """Return True when the GATT-when-active policy says we can disconnect.

        The probe has been in ``ProbeNotInserted`` for >threshold seconds.
        Caller (the daemon) is responsible for actually dropping; the
        supervisor exposes the predicate.
        """
        if self.state.not_inserted_since_ms is None:
            return False
        return (now_ms - self.state.not_inserted_since_ms) >= self.not_inserted_drop_seconds * 1000

    async def _connect_once(self) -> bool:
        """Attempt one connect + subscribe cycle. Returns True on success."""
        async with _CONNECT_LOCK:
            self.state.connection_state = "connecting"
            try:
                client = await self.establish_connection_fn(
                    self.client_factory,
                    self.device,
                    self.probe_serial,
                    disconnected_callback=self._on_disconnected,
                    max_attempts=self.max_attempts,
                    use_services_cache=True,
                )
            except Exception as exc:
                self.state.failed_attempts += 1
                _LOG.warning(
                    "probe %s connect failed (%d/%d): %s",
                    self.probe_serial,
                    self.state.failed_attempts,
                    self.max_attempts,
                    exc,
                )
                return False

        self._client = client
        self._disconnected.clear()

        # Mark connected BEFORE post-connect setup. read_session_information
        # uses write_uart, which gates on state == "connected"; without this
        # transition the bootstrap deadlocks against its own gate. If
        # post-connect setup fails we transition back to "discovered" below.
        self.state.connection_state = "connected"

        try:
            await client.start_notify(UART_RESPONSE_CHAR_UUID, self._on_uart_notification)
            session_id = await self.read_session_information()
            self.state.last_session_id = session_id

            await client.start_notify(PROBE_STATUS_CHAR_UUID, self._on_probe_status_notification)
        except Exception as exc:
            _LOG.warning("probe %s post-connect setup failed: %s", self.probe_serial, exc)
            await self._safe_disconnect()
            self.state.connection_state = "discovered"
            return False

        self.state.failed_attempts = 0
        return True

    async def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            ok = await self._connect_once()
            if not ok:
                attempt += 1
                if attempt >= self.max_attempts:
                    self.state.connection_state = "advertisement_only"
                    _LOG.info(
                        "probe %s exhausted %d connect attempts; advertisement-only",
                        self.probe_serial,
                        self.max_attempts,
                    )
                    # Wait for an explicit reconnect request or stop.
                    waiters = [
                        asyncio.create_task(self._reconnect_request.wait()),
                        asyncio.create_task(self._stop.wait()),
                    ]
                    _done, pending = await asyncio.wait(
                        waiters, return_when=asyncio.FIRST_COMPLETED
                    )
                    for p in pending:
                        p.cancel()
                    self._reconnect_request.clear()
                    attempt = 0
                    continue

                delay = _backoff_delay(attempt)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                    return  # stop was set
                except TimeoutError:
                    continue
            else:
                attempt = 0
                # Block until disconnect, stop, or reconnect-trigger.
                waiters = [
                    asyncio.create_task(self._disconnected.wait()),
                    asyncio.create_task(self._stop.wait()),
                ]
                _, pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()

                await self._safe_disconnect()
                if self._stop.is_set():
                    return
                # natural disconnect — fall through to reconnect loop.
                self.state.connection_state = "discovered"


__all__ = [
    "ACTIVE_STATES",
    "DEFAULT_MAX_ATTEMPTS",
    "PROBE_STATUS_CHAR_UUID",
    "UART_REQUEST_CHAR_UUID",
    "UART_RESPONSE_CHAR_UUID",
    "ProbeSupervisor",
    "StatusCallback",
    "SupervisorState",
]


# Re-export for convenience (used by tests).
ACTIVE_STATES_FOR_GATT = ACTIVE_STATES
# Use cast to keep mypy happy on the public name.
_ = cast(Any, ACTIVE_STATES_FOR_GATT)
