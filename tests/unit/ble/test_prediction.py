"""Tests for the 7-byte prediction status parser + enums."""

from __future__ import annotations

import pytest

from meat_mcp.ble.errors import ProtocolError
from meat_mcp.ble.prediction import (
    PREDICTION_STATUS_BYTES,
    PredictionMode,
    PredictionState,
    PredictionStatus,
    PredictionType,
    encode_prediction_status,
    parse_prediction_status,
)


def _round_trip(status: PredictionStatus) -> PredictionStatus:
    return parse_prediction_status(encode_prediction_status(status))


def test_round_trip_active_prediction() -> None:
    s = PredictionStatus(
        state=PredictionState.PREDICTING,
        mode=PredictionMode.TIME_TO_REMOVAL,
        type=PredictionType.REMOVAL,
        set_point_c=93.3,
        heat_start_c=24.0,
        eta_seconds=1800,
        estimated_core_c=78.5,
    )
    out = _round_trip(s)
    assert out.state == PredictionState.PREDICTING
    assert out.mode == PredictionMode.TIME_TO_REMOVAL
    assert out.type == PredictionType.REMOVAL
    assert out.set_point_c == pytest.approx(93.3, abs=0.05)
    assert out.heat_start_c == pytest.approx(24.0, abs=0.05)
    assert out.eta_seconds == 1800
    assert out.estimated_core_c == pytest.approx(78.5, abs=0.1)


@pytest.mark.parametrize(
    "state",
    [
        PredictionState.PROBE_NOT_INSERTED,
        PredictionState.PROBE_INSERTED,
        PredictionState.COOKING,
        PredictionState.PREDICTING,
        PredictionState.REMOVAL_PREDICTION_DONE,
        PredictionState.UNKNOWN,
    ],
)
def test_each_documented_prediction_state_round_trips(state: PredictionState) -> None:
    s = PredictionStatus(
        state=state,
        mode=PredictionMode.NONE,
        type=PredictionType.NONE,
        set_point_c=0.0,
        heat_start_c=0.0,
        eta_seconds=0,
        estimated_core_c=-20.0,
    )
    assert _round_trip(s).state == state


@pytest.mark.parametrize(
    ("mode", "expected_active"),
    [
        (PredictionMode.NONE, False),
        (PredictionMode.TIME_TO_REMOVAL, True),
        (PredictionMode.REMOVAL_AND_RESTING, True),
        (PredictionMode.RESERVED, True),
    ],
)
def test_has_active_prediction(mode: PredictionMode, expected_active: bool) -> None:
    s = PredictionStatus(
        state=PredictionState.COOKING,
        mode=mode,
        type=PredictionType.NONE,
        set_point_c=70.0,
        heat_start_c=20.0,
        eta_seconds=0,
        estimated_core_c=50.0,
    )
    assert s.has_active_prediction is expected_active


def test_too_short_raises_protocol_error() -> None:
    with pytest.raises(ProtocolError):
        parse_prediction_status(b"\x00" * (PREDICTION_STATUS_BYTES - 1))


def test_too_long_raises_protocol_error() -> None:
    with pytest.raises(ProtocolError):
        parse_prediction_status(b"\x00" * (PREDICTION_STATUS_BYTES + 1))


def test_zero_payload_decodes_to_canonical_idle() -> None:
    out = parse_prediction_status(b"\x00" * PREDICTION_STATUS_BYTES)
    assert out.state == PredictionState.PROBE_NOT_INSERTED
    assert out.mode == PredictionMode.NONE
    assert out.type == PredictionType.NONE
    assert out.set_point_c == 0.0
    assert out.heat_start_c == 0.0
    assert out.eta_seconds == 0
    # raw=0 -> -20.0 °C for estimated core
    assert out.estimated_core_c == -20.0


def test_eta_seconds_17_bit_max_round_trip() -> None:
    # 2^17 - 1 = 131071, ~36.4 hours — beyond any real cook but tests the field width.
    s = PredictionStatus(
        state=PredictionState.PREDICTING,
        mode=PredictionMode.TIME_TO_REMOVAL,
        type=PredictionType.REMOVAL,
        set_point_c=70.0,
        heat_start_c=20.0,
        eta_seconds=131_071,
        estimated_core_c=60.0,
    )
    assert _round_trip(s).eta_seconds == 131_071


def test_reserved_state_values_round_trip() -> None:
    # All 16 nibble values must decode to a real enum (no exception).
    for raw in range(16):
        # Build a one-byte payload with just the state nibble.
        payload = bytes((raw,)) + b"\x00" * (PREDICTION_STATUS_BYTES - 1)
        out = parse_prediction_status(payload)
        assert out.state == PredictionState(raw)
