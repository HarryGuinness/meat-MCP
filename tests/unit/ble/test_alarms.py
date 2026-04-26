"""Tests for the 22-byte alarm-array parser + 44-byte high+low pair."""

from __future__ import annotations

import pytest

from meat_mcp.ble.alarms import (
    ALARM_ARRAY_BYTES,
    ALARM_PAIR_BYTES,
    AlarmStatus,
    encode_alarm_array,
    encode_alarm_status,
    parse_alarm_array,
    parse_alarm_pair,
)
from meat_mcp.ble.errors import ProtocolError


def _slot(
    temp: float,
    *,
    set: bool = False,
    tripped: bool = False,
    alarming: bool = False,
) -> AlarmStatus:
    return AlarmStatus(set=set, tripped=tripped, alarming=alarming, temperature_c=temp)


def test_round_trip_typical_thresholds() -> None:
    items = tuple(_slot(60.0 + i, set=(i % 2 == 0)) for i in range(11))
    raw = encode_alarm_array(items)
    assert len(raw) == ALARM_ARRAY_BYTES
    decoded = parse_alarm_array(raw)
    for orig, dec in zip(items, decoded, strict=True):
        assert dec.set == orig.set
        assert dec.tripped == orig.tripped
        assert dec.alarming == orig.alarming
        assert dec.temperature_c == pytest.approx(orig.temperature_c, abs=0.1)


def test_tripped_bit_decodes_directly() -> None:
    # Plan rule: use the tripped bit, do not re-derive from temperatures.
    items = tuple(_slot(50.0, tripped=True) for _ in range(11))
    raw = encode_alarm_array(items)
    decoded = parse_alarm_array(raw)
    assert all(s.tripped for s in decoded)


def test_alarming_bit_independent_of_set_or_tripped() -> None:
    # alarming=True without set/tripped should round-trip as such.
    item = _slot(50.0, alarming=True)
    raw = encode_alarm_status(item)
    decoded = parse_alarm_array(raw + b"\x00" * (ALARM_ARRAY_BYTES - 2))
    assert decoded[0].alarming is True
    assert decoded[0].set is False
    assert decoded[0].tripped is False


def test_short_array_raises() -> None:
    with pytest.raises(ProtocolError):
        parse_alarm_array(b"\x00" * (ALARM_ARRAY_BYTES - 1))


def test_long_array_raises() -> None:
    with pytest.raises(ProtocolError):
        parse_alarm_array(b"\x00" * (ALARM_ARRAY_BYTES + 1))


def test_parse_alarm_pair_correct_size() -> None:
    body = b"\x00" * ALARM_PAIR_BYTES
    pairs = parse_alarm_pair(body)
    assert len(pairs) == 11
    for p in pairs:
        assert p.high.set is False
        assert p.low.set is False


def test_parse_alarm_pair_short_raises() -> None:
    with pytest.raises(ProtocolError):
        parse_alarm_pair(b"\x00" * (ALARM_PAIR_BYTES - 1))


def test_temperature_at_minus_twenty_zero_raw() -> None:
    item = _slot(-20.0)
    raw = encode_alarm_status(item)
    # Only the 13-bit raw=0; flag bits all zero.
    assert raw == b"\x00\x00"
    decoded = parse_alarm_array(raw + b"\x00" * (ALARM_ARRAY_BYTES - 2))
    assert decoded[0].temperature_c == -20.0


def test_encode_alarm_array_wrong_length_raises() -> None:
    with pytest.raises(ProtocolError):
        encode_alarm_array(tuple(_slot(50.0) for _ in range(10)))
