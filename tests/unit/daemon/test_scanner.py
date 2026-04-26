"""Tests for the Combustion vendor-filtered BLE scanner."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from meat_mcp.daemon.scanner import (
    VENDOR_ID_COMBUSTION,
    CombustionScanner,
    ProbeDiscovery,
)
from tests.fakes.ble import (
    MockBleakScanner,
    make_advertisement_data,
    make_ble_device,
)


@dataclass
class _Sink:
    """Records every discovery the scanner emits."""

    seen: list[ProbeDiscovery] = field(default_factory=list)

    async def __call__(self, discovery: ProbeDiscovery) -> None:
        self.seen.append(discovery)


def _build_advert(*, mode_byte: int = 0, battery: int = 0) -> bytes:
    """Build a minimal 25-byte Combustion advertisement payload.

    Vendor (2) + product type (1) + serial (4) + 13 raw temps + mode byte +
    battery+virtual byte + hop count + overheating + preferences = 25 bytes.
    Serial is the SEC-3 placeholder ``00 11 22 33``.
    """
    body = bytearray(25)
    body[0:2] = VENDOR_ID_COMBUSTION.to_bytes(2, "little")
    body[2] = 0x00  # product type: probe
    body[3:7] = b"\x00\x11\x22\x33"  # placeholder serial
    # T1..T8 packed = leave as zeros (parser tolerant for this test)
    body[20] = mode_byte
    body[21] = battery
    body[22] = 0
    body[23] = 0
    body[24] = 0
    return bytes(body)


async def test_scanner_emits_discovery_for_combustion_advert() -> None:
    sink = _Sink()
    scanner = CombustionScanner(on_discovery=sink, scanner_factory=MockBleakScanner)
    await scanner.start()
    assert isinstance(scanner._scanner, MockBleakScanner)

    payload = _build_advert()
    advertisement = make_advertisement_data(manufacturer_payload=payload, rssi=-44)
    device = make_ble_device(address="AA:BB:CC:DD:EE:11", name="Probe1")

    scanner._scanner.replay([(device, advertisement)])

    # Discovery dispatch is scheduled as an asyncio task; let it run.
    await asyncio.sleep(0)

    assert len(sink.seen) == 1
    discovery = sink.seen[0]
    assert discovery.device.address == "AA:BB:CC:DD:EE:11"
    assert discovery.advertisement.serial == "33221100"
    assert discovery.rssi == -44

    await scanner.stop()
    assert scanner._scanner is None


async def test_scanner_ignores_non_combustion_manufacturer_data() -> None:
    sink = _Sink()
    scanner = CombustionScanner(on_discovery=sink, scanner_factory=MockBleakScanner)
    await scanner.start()

    # Manufacturer ID 0x1234 is not Combustion → ignored.
    from bleak.backends.scanner import AdvertisementData

    other = AdvertisementData(
        local_name="Other",
        manufacturer_data={0x1234: b"\x00" * 22},
        service_data={},
        service_uuids=[],
        tx_power=None,
        rssi=-60,
        platform_data=(),
    )
    scanner._scanner.replay([(make_ble_device(), other)])
    await asyncio.sleep(0)
    assert sink.seen == []

    await scanner.stop()


async def test_scanner_swallows_malformed_combustion_advert() -> None:
    """A 0x09C7 payload that fails parsing must not raise out of the callback."""
    sink = _Sink()
    scanner = CombustionScanner(on_discovery=sink, scanner_factory=MockBleakScanner)
    await scanner.start()

    too_short = make_advertisement_data(manufacturer_payload=b"\xc7\x09\x00")
    scanner._scanner.replay([(make_ble_device(), too_short)])
    await asyncio.sleep(0)
    assert sink.seen == []  # parser raised ProtocolError → swallowed

    await scanner.stop()


async def test_start_and_stop_are_idempotent() -> None:
    sink = _Sink()
    scanner = CombustionScanner(on_discovery=sink, scanner_factory=MockBleakScanner)
    await scanner.start()
    await scanner.start()  # no-op, no error
    await scanner.stop()
    await scanner.stop()  # no-op, no error
