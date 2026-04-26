"""BleakScanner adapter filtering on the Combustion vendor ID.

Scans manufacturer-data ``0x09C7`` adverts. On a successful parse, emits a
``ProbeDiscovered`` event the supervisor uses to spawn (or reuse) a probe
supervisor. Rediscovery of an already-known probe just refreshes the
in-memory cache (RSSI, last-seen).

Vendor-ID byte order
--------------------

Bluetooth Manufacturer Specific Data is little-endian on the wire — the
``0x09C7`` value arrives as bytes ``0xC7 0x09``. Bleak hands us the
manufacturer key as the integer ``0x09C7`` already (bleak does the byte
swap for us) so we filter on the integer key directly. The advertisement
payload parser also re-validates the embedded vendor field as a
defense-in-depth check.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from bleak import BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from meat_mcp.ble import (
    AdvertisementPayload,
    ProtocolError,
    parse_advertisement,
)

_LOG = logging.getLogger(__name__)

VENDOR_ID_COMBUSTION = 0x09C7


@dataclass(frozen=True)
class ProbeDiscovery:
    """Decoded discovery event the daemon's supervisor consumes."""

    device: BLEDevice
    advertisement: AdvertisementPayload
    rssi: int


# Async callback signature emitted by the scanner when a Combustion advert
# is successfully decoded.
DiscoveryCallback = Callable[[ProbeDiscovery], Awaitable[None]]


@dataclass
class CombustionScanner:
    """Wraps :class:`BleakScanner` with a Combustion-vendor filter.

    The scanner does NOT track per-probe state — that's the daemon's job.
    The scanner just emits events for every successful parse.
    """

    on_discovery: DiscoveryCallback
    scanner_factory: Callable[..., BleakScanner] = BleakScanner
    _scanner: BleakScanner | None = None
    _started: bool = False
    # Held strong references to in-flight discovery dispatch tasks so they
    # are not garbage collected mid-flight (RUF006).
    _pending_dispatches: set[asyncio.Task[None]] = field(default_factory=set)

    async def start(self) -> None:
        if self._started:
            return
        self._scanner = self.scanner_factory(detection_callback=self._on_detection)
        await self._scanner.start()
        self._started = True

    async def stop(self) -> None:
        if not self._started or self._scanner is None:
            return
        try:
            await self._scanner.stop()
        finally:
            self._scanner = None
            self._started = False

    def _on_detection(self, device: BLEDevice, ad: AdvertisementData) -> None:
        """Bleak detection callback — schedules async dispatch.

        Bleak's detection_callback may be called from a thread or event-loop
        callback context; we don't block here. Parsing happens synchronously
        (it's pure-Python) and the dispatch fans out via an asyncio task.
        """
        payload_bytes = ad.manufacturer_data.get(VENDOR_ID_COMBUSTION)
        if payload_bytes is None:
            return

        # Bleak strips the 2-byte vendor ID from manufacturer_data values,
        # but the parser expects the full 25-byte advertisement layout
        # (vendor at offset 0). Reattach the LE-encoded vendor.
        full_payload = (
            VENDOR_ID_COMBUSTION.to_bytes(2, "little") + payload_bytes
            if not (
                len(payload_bytes) >= 2
                and int.from_bytes(payload_bytes[:2], "little") == VENDOR_ID_COMBUSTION
            )
            else bytes(payload_bytes)
        )

        try:
            advertisement = parse_advertisement(full_payload)
        except ProtocolError as exc:
            _LOG.debug("ignoring malformed combustion advert from %s: %s", device.address, exc)
            return

        discovery = ProbeDiscovery(
            device=device,
            advertisement=advertisement,
            rssi=ad.rssi,
        )
        # Schedule the async callback. Don't await — we may be in a
        # non-async context.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - defensive
            return
        task = loop.create_task(self.on_discovery(discovery))
        self._pending_dispatches.add(task)
        task.add_done_callback(self._pending_dispatches.discard)
