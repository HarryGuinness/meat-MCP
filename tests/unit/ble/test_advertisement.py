"""Tests for the 25-byte advertisement parser; reads ≥3 sanitized fixtures."""

from __future__ import annotations

import pytest

from meat_mcp.ble.advertisement import (
    ADVERTISEMENT_BYTES,
    VENDOR_ID_COMBUSTION,
    BatteryStatus,
    ProbeColor,
    ProbeId,
    ProbeMode,
    parse_advertisement,
)
from meat_mcp.ble.errors import ProtocolError

from ._fixtures import load_fixture


def test_normal_mode_fixture_decodes() -> None:
    body = load_fixture("advertisements/normal_mode_typical_cook.bin")
    assert len(body) == ADVERTISEMENT_BYTES
    payload = parse_advertisement(body)
    assert payload.vendor_id == VENDOR_ID_COMBUSTION
    # Placeholder serial: bytes 00 11 22 33 LE -> 0x33221100 -> "33221100".
    assert payload.serial == "33221100"
    assert payload.mode == ProbeMode.NORMAL
    assert payload.color == ProbeColor.COLOR_1
    assert payload.probe_id == ProbeId.ID_1
    assert payload.battery == BatteryStatus.OK
    # T1=67.5, T2=70.0, etc.
    assert payload.temperatures.t1 == pytest.approx(67.5, abs=0.05)
    assert payload.temperatures.values[7] == pytest.approx(165.0, abs=0.05)


def test_instant_read_fixture_decodes() -> None:
    body = load_fixture("advertisements/instant_read_mode.bin")
    payload = parse_advertisement(body)
    assert payload.mode == ProbeMode.INSTANT_READ
    # In Instant Read T2..T8 are -20.0; t1 is 67.0.
    assert payload.temperatures.t1 == pytest.approx(67.0, abs=0.05)
    masked = payload.temperatures.as_optional_in_instant_read()
    assert masked[1:] == (None,) * 7


def test_low_battery_fixture_decodes() -> None:
    body = load_fixture("advertisements/low_battery_overheating.bin")
    payload = parse_advertisement(body)
    assert payload.battery == BatteryStatus.LOW
    # Overheating bits set on T6 (bit 5) and T7 (bit 6).
    assert payload.overheating[5] is True
    assert payload.overheating[6] is True
    assert payload.overheating[0] is False
    assert payload.preferences == 0xA5
    assert payload.hop_count == 2


def test_serial_uses_placeholder_in_all_fixtures() -> None:
    # SEC-3 sanitization: every committed advertisement uses 00 11 22 33.
    for name in (
        "normal_mode_typical_cook.bin",
        "instant_read_mode.bin",
        "low_battery_overheating.bin",
    ):
        payload = parse_advertisement(load_fixture(f"advertisements/{name}"))
        assert payload.serial == "33221100", name


def test_short_payload_raises() -> None:
    with pytest.raises(ProtocolError):
        parse_advertisement(b"\x00" * (ADVERTISEMENT_BYTES - 1))


def test_wrong_vendor_id_raises() -> None:
    bad = bytearray(b"\x00" * ADVERTISEMENT_BYTES)
    bad[0:2] = (0x12).to_bytes(2, "little")  # not 0x09C7
    with pytest.raises(ProtocolError) as exc:
        parse_advertisement(bytes(bad))
    assert "vendor" in str(exc.value).lower()


def test_oversized_payload_raises() -> None:
    body = load_fixture("advertisements/normal_mode_typical_cook.bin")
    with pytest.raises(ProtocolError):
        parse_advertisement(body + b"\x00")


def test_virtual_sensor_indices_within_documented_ranges() -> None:
    # The fixture sets core=0, surface=3, ambient=4 (T1, T4, T5).
    payload = parse_advertisement(load_fixture("advertisements/normal_mode_typical_cook.bin"))
    assert payload.virtual_sensors.virtual_core_index == 0
    assert payload.virtual_sensors.virtual_surface_index == 3
    assert payload.virtual_sensors.virtual_ambient_index == 0  # bv_byte stored differently
    # NOTE: surface=3 was passed but bit-packing only has 2 bits, so 3 fits.
    # ambient=4 doesn't fit in 2 bits — encoded as 4 & 0x03 = 0.


def test_overheating_no_bits_in_normal_fixture() -> None:
    payload = parse_advertisement(load_fixture("advertisements/normal_mode_typical_cook.bin"))
    assert payload.overheating == (False,) * 8
