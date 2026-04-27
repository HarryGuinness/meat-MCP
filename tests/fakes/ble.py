"""BLE fakes for unit + integration tests.

This file provides:

- :class:`MockBleakScanner` — supports :meth:`replay` to fire the
  registered ``detection_callback`` synchronously with synthesized
  ``(BLEDevice, AdvertisementData)`` tuples.
- :class:`MockBleakClient` — implements the subset of the bleak client
  surface the daemon exercises: ``__aenter__`` / ``__aexit__`` /
  ``connect`` / ``disconnect`` / ``is_connected`` / ``start_notify`` /
  ``write_gatt_char`` / ``unsubscribe``. The client carries a list of
  pre-built Probe Status notification payloads and emits them on demand.
- :func:`replay_cook` — convenience helper to drive a sequence of
  pre-built Probe Status frames through a :class:`MockBleakClient`.
- :func:`expect_writes` — assertion helper that compares the order of
  UART opcodes captured by :attr:`MockBleakClient.uart_writes` against
  an expected sequence.

The "name + magic header" fixture-loader concerns live in
``tests/fakes/cooks.py`` so this module stays focused on the bleak
surface. Existing U4/U6/U7a test imports (``MockBleakScanner``,
``MockBleakClient``, ``fake_establish_connection``,
``make_advertisement_data``, ``make_ble_device``) are preserved.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from meat_mcp.ble import encode_frame
from meat_mcp.ble.uart import MessageType


def make_advertisement_data(
    *,
    manufacturer_payload: bytes,
    rssi: int = -55,
    local_name: str | None = "MockProbe",
) -> AdvertisementData:
    """Build an :class:`AdvertisementData` with a Combustion vendor entry.

    Bleak strips the 2-byte vendor ID from the manufacturer-data values it
    hands the detection callback (the dict key carries the vendor ID
    already as the integer 0x09C7), so we mirror that convention: pass the
    23-byte tail (advertisement minus the vendor bytes) as the dict value.
    """
    manufacturer_data: dict[int, bytes] = {0x09C7: bytes(manufacturer_payload[2:])}
    return AdvertisementData(
        local_name=local_name,
        manufacturer_data=manufacturer_data,
        service_data={},
        service_uuids=[],
        tx_power=None,
        rssi=rssi,
        platform_data=(),
    )


def make_ble_device(*, address: str = "AA:BB:CC:DD:EE:FF", name: str = "MockProbe") -> BLEDevice:
    return BLEDevice(address=address, name=name, details={})


@dataclass
class MockBleakScanner:
    """Bleak-compatible scanner shim for unit tests.

    Pass a ``detection_callback`` via the constructor (as bleak does), then
    drive discoveries with :meth:`replay`.
    """

    detection_callback: Callable[[BLEDevice, AdvertisementData], Any] | None = None
    started: bool = False

    def __init__(
        self,
        detection_callback: Callable[[BLEDevice, AdvertisementData], Any] | None = None,
        **_: Any,
    ) -> None:
        self.detection_callback = detection_callback
        self.started = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.started = False

    def replay(self, events: list[tuple[BLEDevice, AdvertisementData]]) -> None:
        """Synchronously fire the detection callback for each entry."""
        cb = self.detection_callback
        if cb is None:
            return
        for device, ad in events:
            cb(device, ad)


@dataclass
class _NotifyCallback:
    """Bookkeeping for a registered notify subscription."""

    handler: Callable[[Any, bytearray], Awaitable[None] | None]


@dataclass
class MockBleakClient:
    """Bleak-compatible client shim for unit tests.

    Construct with the parsed-payload bytes of one or more Probe Status
    notifications; call :meth:`emit_status` to fire them at the registered
    handler. UART writes are queued in :attr:`uart_writes` and the client
    can be told to respond via :meth:`emit_uart_response`.
    """

    device: BLEDevice = field(default_factory=lambda: make_ble_device())
    name: str = "MockProbe"
    is_connected: bool = False
    notify_handlers: dict[str, _NotifyCallback] = field(default_factory=dict)
    uart_writes: list[bytes] = field(default_factory=list)
    auto_session_id: int | None = 0xCAFE_F00D

    def __init__(
        self,
        device: BLEDevice | None = None,
        *,
        auto_session_id: int | None = 0xCAFE_F00D,
        **_: Any,
    ) -> None:
        self.device = device if device is not None else make_ble_device()
        self.name = getattr(self.device, "name", "MockProbe") or "MockProbe"
        self.is_connected = False
        self.notify_handlers = {}
        self.uart_writes = []
        self.auto_session_id = auto_session_id
        self._disconnected_callback: Callable[[Any], None] | None = None

    # --- async context manager -----------------------------------------

    async def __aenter__(self) -> MockBleakClient:
        await self.connect()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.disconnect()

    # --- connection ---------------------------------------------------

    async def connect(self) -> bool:
        self.is_connected = True
        return True

    async def disconnect(self) -> bool:
        was_connected = self.is_connected
        self.is_connected = False
        if was_connected and self._disconnected_callback is not None:
            self._disconnected_callback(self)
        return True

    def trigger_disconnect(self) -> None:
        """Simulate a backend-driven disconnect."""
        self.is_connected = False
        if self._disconnected_callback is not None:
            self._disconnected_callback(self)

    # --- notifications ------------------------------------------------

    async def start_notify(
        self,
        char_uuid: str,
        handler: Callable[[Any, bytearray], Awaitable[None] | None],
    ) -> None:
        self.notify_handlers[char_uuid.lower()] = _NotifyCallback(handler=handler)

    async def stop_notify(self, char_uuid: str) -> None:
        self.notify_handlers.pop(char_uuid.lower(), None)

    # --- UART --------------------------------------------------------

    async def write_gatt_char(
        self, _char_uuid: str, data: bytes | bytearray, response: bool = False
    ) -> None:
        self.uart_writes.append(bytes(data))
        # Auto-respond to Read Session Information (0x03) so the supervisor
        # can complete its post-connect setup without test boilerplate.
        if self.auto_session_id is not None and len(data) >= 6 and data[4] == 0x03:
            payload = self.auto_session_id.to_bytes(4, "little") + b"\x00\x00"
            frame = encode_frame(MessageType.READ_SESSION_INFO, payload)
            await self.emit_uart_response(frame)

    async def emit_uart_response(self, frame: bytes) -> None:
        """Deliver ``frame`` as a UART response notification."""
        await self._emit("00000103-caab-3792-3d44-97ae51c1407a", frame)

    async def emit_status(self, payload: bytes) -> None:
        """Deliver ``payload`` as a Probe Status notification."""
        await self._emit("00000101-caab-3792-3d44-97ae51c1407a", payload)

    async def _emit(self, char_uuid: str, payload: bytes) -> None:
        cb = self.notify_handlers.get(char_uuid.lower())
        if cb is None:
            return
        result = cb.handler(char_uuid, bytearray(payload))
        if asyncio.iscoroutine(result):
            await result


async def fake_establish_connection(
    client_class: type,
    device: BLEDevice,
    name: str,
    *,
    disconnected_callback: Callable[[Any], None] | None = None,
    max_attempts: int = 6,
    use_services_cache: bool = True,
    **_: Any,
) -> MockBleakClient:
    """Drop-in replacement for ``bleak_retry_connector.establish_connection``.

    Returns a freshly-constructed ``MockBleakClient`` (the ``client_class``
    arg is honored for type-compat but always resolves to the mock here).
    """
    if issubclass(client_class, MockBleakClient):
        client = client_class(device=device)
    else:
        client = MockBleakClient(device=device)
    await client.connect()
    client._disconnected_callback = disconnected_callback
    return client


async def replay_cook(
    client: MockBleakClient,
    frames: Iterable[bytes],
    *,
    interval_s: float = 0.0,
) -> None:
    """Drive a sequence of pre-built Probe Status frames through ``client``.

    Each frame is delivered via :meth:`MockBleakClient.emit_status`. When
    ``interval_s`` is positive, ``asyncio.sleep`` runs between frames so
    integration tests can observe time-windowed behaviour (rate limits,
    sample-pipeline backpressure) without hand-rolled delays. The default
    ``interval_s=0.0`` skips the sleep entirely so unit tests stay fast.

    Pairs naturally with ``tests/fakes/cooks.load_cook_frames(name)``,
    which decodes a length-prefixed multi-frame fixture file into a list
    of ready-to-emit payload bytes.
    """
    for index, frame in enumerate(frames):
        if interval_s > 0 and index > 0:
            await asyncio.sleep(interval_s)
        await client.emit_status(frame)


def expect_writes(client: MockBleakClient, opcodes: Iterable[int]) -> None:
    """Assert the captured UART writes' opcodes match ``opcodes`` in order.

    Each entry in :attr:`MockBleakClient.uart_writes` is a 6-byte header
    + payload frame (per :func:`meat_mcp.ble.encode_frame`); the opcode
    sits at byte index 4. Raises :class:`AssertionError` with a
    descriptive diff on mismatch so test failures point at the offending
    opcode index rather than a raw bytes-vs-bytes blob.
    """
    expected = list(opcodes)
    actual = [bytes(write)[4] if len(write) > 4 else -1 for write in client.uart_writes]
    if actual != expected:
        raise AssertionError(f"UART opcode order mismatch: expected={expected!r} actual={actual!r}")


__all__ = [
    "MockBleakClient",
    "MockBleakScanner",
    "expect_writes",
    "fake_establish_connection",
    "make_advertisement_data",
    "make_ble_device",
    "replay_cook",
]
