"""Tests for the 13-byte T1-T8 unpacker and its inverse."""

from __future__ import annotations

import pytest

from meat_mcp.ble.errors import ProtocolError
from meat_mcp.ble.probe_temperatures import (
    PROBE_TEMPERATURE_BYTES,
    ProbeTemperatures,
    encode_probe_temperatures,
    parse_probe_temperatures,
)


def test_round_trip_typical_values() -> None:
    values = (67.5, 70.0, 72.5, 80.0, 95.0, 110.0, 130.0, 165.0)
    raw = encode_probe_temperatures(values)
    assert len(raw) == PROBE_TEMPERATURE_BYTES
    decoded = parse_probe_temperatures(raw)
    for v, d in zip(values, decoded.values, strict=True):
        # Quantization step is 0.05 °C — equality within ±0.05.
        assert abs(v - d) <= 0.05, f"{v} -> {d}"


def test_round_trip_at_min_and_max_raw() -> None:
    # raw 0 -> -20.0 °C; raw 0x1FFF -> +389.55 °C.
    boundary = (-20.0, 389.55, -20.0, 389.55, -20.0, 389.55, -20.0, 389.55)
    raw = encode_probe_temperatures(boundary)
    decoded = parse_probe_temperatures(raw)
    for v, d in zip(boundary, decoded.values, strict=True):
        assert abs(v - d) <= 0.05


def test_instant_read_t1_only() -> None:
    # In Instant Read, T1 carries data and T2..T8 are raw=0 (= -20.0 °C).
    values = (67.0, -20.0, -20.0, -20.0, -20.0, -20.0, -20.0, -20.0)
    raw = encode_probe_temperatures(values)
    decoded = parse_probe_temperatures(raw)
    assert decoded.t1 == pytest.approx(67.0, abs=0.05)
    masked = decoded.as_optional_in_instant_read()
    assert masked[0] == pytest.approx(67.0, abs=0.05)
    assert masked[1:] == (None,) * 7


def test_too_short_raises_protocol_error() -> None:
    with pytest.raises(ProtocolError) as exc:
        parse_probe_temperatures(b"\x00" * 12)
    assert "13" in str(exc.value)


def test_too_long_raises_protocol_error() -> None:
    with pytest.raises(ProtocolError):
        parse_probe_temperatures(b"\x00" * 14)


def test_zeroed_payload_decodes_to_minus_twenty() -> None:
    decoded = parse_probe_temperatures(b"\x00" * PROBE_TEMPERATURE_BYTES)
    assert decoded.values == (-20.0, -20.0, -20.0, -20.0, -20.0, -20.0, -20.0, -20.0)


def test_t1_and_t8_properties() -> None:
    values = (1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0)
    decoded = parse_probe_temperatures(encode_probe_temperatures(values))
    assert decoded.t1 == pytest.approx(1.0, abs=0.05)
    assert decoded.t8 == pytest.approx(8.0, abs=0.05)


def test_temperatures_dataclass_is_frozen() -> None:
    from dataclasses import FrozenInstanceError

    t = ProbeTemperatures(values=(1.0,) * 8)
    with pytest.raises(FrozenInstanceError):
        t.values = (2.0,) * 8  # type: ignore[misc]
