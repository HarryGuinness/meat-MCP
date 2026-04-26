"""Tests for the Probe Status notification parser."""

from __future__ import annotations

import pytest

from meat_mcp.ble.advertisement import BatteryStatus, ProbeMode
from meat_mcp.ble.errors import ProtocolError
from meat_mcp.ble.prediction import PredictionMode, PredictionState
from meat_mcp.ble.probe_status import (
    PROBE_STATUS_MAX_BYTES,
    PROBE_STATUS_MIN_BYTES,
    parse_probe_status,
)

from ._fixtures import load_fixture


def test_active_cook_predicting_fixture_decodes() -> None:
    body = load_fixture("probe_status/active_cook_predicting.bin")
    assert len(body) == PROBE_STATUS_MAX_BYTES
    status = parse_probe_status(body)
    assert status.min_sequence_number == 100
    assert status.max_sequence_number == 4321
    assert status.mode == ProbeMode.NORMAL
    assert status.battery == BatteryStatus.OK
    assert status.prediction.state == PredictionState.PREDICTING
    assert status.prediction.mode == PredictionMode.TIME_TO_REMOVAL
    assert status.prediction.eta_seconds == 1800
    assert status.prediction.set_point_c == pytest.approx(93.3, abs=0.05)
    assert status.high_alarms is not None
    assert len(status.high_alarms) == 11
    assert status.low_alarms is not None
    assert len(status.low_alarms) == 11


def test_idle_alarm_tripped_fixture_decodes() -> None:
    body = load_fixture("probe_status/idle_alarm_tripped.bin")
    status = parse_probe_status(body)
    assert status.prediction.state == PredictionState.PROBE_NOT_INSERTED
    assert status.prediction.mode == PredictionMode.NONE
    assert status.high_alarms is not None
    # T1 high alarm tripped at 80°C in this fixture.
    t1_high = status.high_alarms[0]
    assert t1_high.set is True
    assert t1_high.tripped is True
    assert t1_high.alarming is True
    assert t1_high.temperature_c == pytest.approx(80.0, abs=0.1)
    # All others not tripped.
    for slot in status.high_alarms[1:]:
        assert slot.tripped is False
    for slot in status.low_alarms or []:
        assert slot.tripped is False


def test_minimum_30_byte_payload_decodes() -> None:
    # Construct a valid 30-byte minimum: zero-fill for all sub-fields.
    payload = b"\x00" * PROBE_STATUS_MIN_BYTES
    status = parse_probe_status(payload)
    assert status.min_sequence_number == 0
    assert status.high_alarms is None  # short payload omits trailing sections
    assert status.low_alarms is None
    assert status.preferences is None


def test_payload_too_short_raises() -> None:
    with pytest.raises(ProtocolError):
        parse_probe_status(b"\x00" * (PROBE_STATUS_MIN_BYTES - 1))


def test_payload_too_long_raises() -> None:
    with pytest.raises(ProtocolError):
        parse_probe_status(b"\x00" * (PROBE_STATUS_MAX_BYTES + 1))


def test_overheating_bitfield_decodes_per_sensor() -> None:
    body = load_fixture("probe_status/active_cook_predicting.bin")
    status = parse_probe_status(body)
    assert status.overheating == (False,) * 8


def test_full_payload_overheating_byte_set() -> None:
    # Hand-modify the loaded fixture to set overheating byte.
    body = bytearray(load_fixture("probe_status/active_cook_predicting.bin"))
    body[48] = 0b00100100  # T3 (bit 2) and T6 (bit 5) overheating
    status = parse_probe_status(bytes(body))
    assert status.overheating == (False, False, True, False, False, True, False, False)


def test_food_safe_blocks_passthrough_as_bytes() -> None:
    body = load_fixture("probe_status/active_cook_predicting.bin")
    status = parse_probe_status(body)
    assert status.food_safe_data is not None
    assert len(status.food_safe_data) == 10
    assert status.food_safe_status is not None
    assert len(status.food_safe_status) == 8
