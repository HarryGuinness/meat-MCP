"""Tests for the v0.1 UART command encoders + response parser."""

from __future__ import annotations

import pytest

from meat_mcp.ble.alarms import AlarmStatus, SensorAlarm
from meat_mcp.ble.commands import (
    SET_ALARMS_TEMP_MAX_C,
    SET_ALARMS_TEMP_MIN_C,
    SET_PREDICTION_TEMP_MAX_C,
    SET_PREDICTION_TEMP_MIN_C,
    empty_sensor_alarms,
    encode_read_session_information,
    encode_set_alarms,
    encode_set_prediction,
    parse_response,
    parse_set_prediction,
)
from meat_mcp.ble.errors import OutOfRangeError, ProtocolError
from meat_mcp.ble.prediction import PredictionMode
from meat_mcp.ble.uart import HEADER_BYTES, MessageType

# --- Set Prediction -------------------------------------------------------


def test_encode_set_prediction_round_trip_at_93_3c_time_to_removal() -> None:
    # The exact example documented in the Android source comments:
    # 32.5 °C -> 0x145; with mode=2 (REMOVAL_AND_RESTING) -> 0x945 -> bytes 0x45 0x09.
    frame = encode_set_prediction(32.5, PredictionMode.REMOVAL_AND_RESTING)
    decoded = parse_response(frame)
    assert decoded.message_type == int(MessageType.SET_PREDICTION)
    assert decoded.payload == b"\x45\x09"


def test_encode_set_prediction_round_trip_via_payload_decode() -> None:
    frame = encode_set_prediction(73.0, PredictionMode.TIME_TO_REMOVAL)
    decoded = parse_response(frame)
    parsed = parse_set_prediction(decoded.payload)
    assert parsed.set_point_c == pytest.approx(73.0, abs=0.05)
    assert parsed.mode == PredictionMode.TIME_TO_REMOVAL


def test_encode_set_prediction_at_min_bound_succeeds() -> None:
    frame = encode_set_prediction(SET_PREDICTION_TEMP_MIN_C, PredictionMode.TIME_TO_REMOVAL)
    parsed = parse_set_prediction(parse_response(frame).payload)
    assert parsed.set_point_c == pytest.approx(0.0, abs=0.05)


def test_encode_set_prediction_above_user_safety_raises() -> None:
    # Plan rule: user-safety bound is [0, 110] °C. 500.0 must raise.
    with pytest.raises(OutOfRangeError) as exc:
        encode_set_prediction(500.0, PredictionMode.TIME_TO_REMOVAL)
    assert exc.value.field == "temp_c"
    assert exc.value.value == 500.0


def test_encode_set_prediction_negative_raises() -> None:
    with pytest.raises(OutOfRangeError):
        encode_set_prediction(-5.0, PredictionMode.TIME_TO_REMOVAL)


def test_encode_set_prediction_above_wire_max_raises() -> None:
    # Wire ceiling is 102.3 °C (10-bit raw max). Anything in (102.3, 110] is
    # within user-safety but we still hard-reject rather than silently saturate.
    with pytest.raises(OutOfRangeError):
        encode_set_prediction(108.0, PredictionMode.TIME_TO_REMOVAL)


def test_encode_set_prediction_at_user_safety_max_raises_due_to_wire() -> None:
    # 110 °C is the documented user-safety max but exceeds the 10-bit wire
    # field. The encoder rejects rather than silently truncating.
    with pytest.raises(OutOfRangeError):
        encode_set_prediction(SET_PREDICTION_TEMP_MAX_C, PredictionMode.TIME_TO_REMOVAL)


def test_set_prediction_no_bytes_emitted_on_reject() -> None:
    # Caller must never see partial bytes from a reject.
    try:
        encode_set_prediction(500.0, PredictionMode.TIME_TO_REMOVAL)
    except OutOfRangeError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected OutOfRangeError")


# --- Set Alarms -----------------------------------------------------------


def _alarm_with_temps(high: float, low: float) -> SensorAlarm:
    return SensorAlarm(
        high=AlarmStatus(set=True, tripped=False, alarming=False, temperature_c=high),
        low=AlarmStatus(set=True, tripped=False, alarming=False, temperature_c=low),
    )


def test_encode_set_alarms_typical() -> None:
    alarms = list(empty_sensor_alarms())
    alarms[0] = _alarm_with_temps(high=205.0, low=70.0)
    frame = encode_set_alarms(tuple(alarms))
    decoded = parse_response(frame)
    assert decoded.message_type == int(MessageType.SET_PROBE_HIGH_LOW_ALARM)
    # Payload is 22 bytes high alarms + 22 bytes low alarms = 44.
    assert len(decoded.payload) == 44


def test_encode_set_alarms_high_above_max_raises() -> None:
    alarms = list(empty_sensor_alarms())
    alarms[0] = _alarm_with_temps(high=300.0, low=70.0)
    with pytest.raises(OutOfRangeError) as exc:
        encode_set_alarms(tuple(alarms))
    # Field name carries which sensor and which side failed.
    assert "alarms[0].high" in exc.value.field


def test_encode_set_alarms_low_below_min_raises() -> None:
    alarms = list(empty_sensor_alarms())
    alarms[3] = _alarm_with_temps(high=80.0, low=-50.0)
    with pytest.raises(OutOfRangeError) as exc:
        encode_set_alarms(tuple(alarms))
    assert "alarms[3].low" in exc.value.field


def test_encode_set_alarms_at_bounds_succeeds() -> None:
    alarms = list(empty_sensor_alarms())
    alarms[0] = _alarm_with_temps(high=SET_ALARMS_TEMP_MAX_C, low=SET_ALARMS_TEMP_MIN_C)
    frame = encode_set_alarms(tuple(alarms))
    assert len(frame) == HEADER_BYTES + 44


def test_encode_set_alarms_wrong_count_raises() -> None:
    with pytest.raises(ProtocolError):
        encode_set_alarms(tuple(empty_sensor_alarms()[:10]))


# --- Read Session Information --------------------------------------------


def test_encode_read_session_information_is_empty_payload() -> None:
    frame = encode_read_session_information()
    decoded = parse_response(frame)
    assert decoded.message_type == int(MessageType.READ_SESSION_INFO)
    assert decoded.payload == b""
    assert len(frame) == HEADER_BYTES
