"""UART command encoders + response parsers for v0.1.

Three commands are in scope (per the plan's U2 Approach):

- ``Set Prediction (0x05)`` — :func:`encode_set_prediction`. Sets the cook
  target temperature and prediction mode.
- ``Set Probe High/Low Alarms (0x0B)`` — :func:`encode_set_alarms`. Sets
  per-sensor high and low alarm thresholds.
- ``Read Session Information (0x03)`` — :func:`encode_read_session_information`.
  Empty payload; the response carries the probe's ``session_id`` used by
  U4's cook segmenter.

User-safety guard rails (load-bearing security finding ADV-3 from the plan
deepening pass)
---------------------------------------------------------------------------

Both write commands HARD-REJECT out-of-range inputs. The previous design
had been to silently clamp at the encoded ceiling (``0x3FF`` for the
10-bit prediction set point); that's the failure mode an LLM agent will
ignore — it asks for ``set_target=500°C``, gets back "ok", and the user
has been silently overruled with no signal. The fix is to raise
:class:`OutOfRangeError` and emit zero bytes.

Bounds enforced here:

- ``set_prediction.temp_c`` ∈ [0, 110] °C — the documented sous-vide-to-
  brisket window. The probe's wire range is wider; the bounds are a
  user-safety choice, not a wire-format limit.
- ``set_alarms.temp_c`` ∈ [-20, 250] °C — the wire format's full range,
  asserted explicitly so a typo in degrees-Fahrenheit doesn't slip
  through (e.g. ``250°F = 121°C`` is fine; ``500°F`` would be rejected).
"""

from __future__ import annotations

from dataclasses import dataclass

from meat_mcp.ble.alarms import (
    AlarmStatus,
    SensorAlarm,
    encode_alarm_status,
)
from meat_mcp.ble.errors import OutOfRangeError, ProtocolError
from meat_mcp.ble.prediction import PredictionMode
from meat_mcp.ble.uart import (
    HEADER_BYTES,
    MessageType,
    UartFrame,
    decode_frame,
    encode_frame,
)

# User-safety bounds. Documented in the plan's defense-in-depth section
# (see Key Technical Decisions → Write-path defense in depth). Any agent
# requesting outside these bounds gets a hard reject AND zero bytes
# emitted — no side effects, no partial state.
SET_PREDICTION_TEMP_MIN_C = 0.0
SET_PREDICTION_TEMP_MAX_C = 110.0
SET_ALARMS_TEMP_MIN_C = -20.0
SET_ALARMS_TEMP_MAX_C = 250.0

# Bit-packing constants for Set Prediction (Android `SetPredictionRequest.kt`).
# Per Combustion's wire format: 10 bits set_point*10, 2 bits mode, 4 bits reserved.
_PREDICTION_SET_POINT_MASK = 0x3FF  # 10 bits
_PREDICTION_MODE_SHIFT = 10  # mode occupies bits [11..10]; bits [15..12] reserved=0


# --- Set Prediction -------------------------------------------------------


@dataclass(frozen=True)
class SetPredictionRequest:
    """Decoded form of a Set Prediction command (used by tests)."""

    set_point_c: float
    mode: PredictionMode


def encode_set_prediction(temp_c: float, mode: PredictionMode) -> bytes:
    """Encode a ``Set Prediction (0x05)`` UART frame.

    ``temp_c`` is the desired final cook temperature. **Hard-rejects**
    values outside [0, 110] °C with :class:`OutOfRangeError`; no bytes
    are emitted. ``mode`` selects the prediction algorithm (see
    :class:`PredictionMode`). Returns the full UART frame including the
    6-byte header and CRC.

    Note on the wire field: the 10-bit set-point field caps at raw=1023,
    which is 102.3 °C. The user-safety upper bound documented in the plan
    is 110 °C — slightly above the wire ceiling. We enforce **both**: the
    user-safety bound first (so an LLM that asks for 500°C gets a clean
    "out of [0, 110] °C"), then the wire-encoding bound (so 105°C, which
    is in user-safety range but doesn't fit, also fails loudly rather
    than silently saturating to 102.3°C the way the Android SDK does).
    """
    if not (SET_PREDICTION_TEMP_MIN_C <= temp_c <= SET_PREDICTION_TEMP_MAX_C):
        raise OutOfRangeError(
            "temp_c",
            float(temp_c),
            low=SET_PREDICTION_TEMP_MIN_C,
            high=SET_PREDICTION_TEMP_MAX_C,
            unit="°C",
        )

    raw_set_point = round(temp_c * 10.0)
    # Wire field is 10 bits = max raw 1023 = max 102.3 °C. Reject loudly
    # rather than silently saturating (the Android SDK clamps; we don't).
    if not (0 <= raw_set_point <= _PREDICTION_SET_POINT_MASK):
        raise OutOfRangeError(
            "temp_c (wire encoding)",
            float(temp_c),
            low=0.0,
            high=_PREDICTION_SET_POINT_MASK / 10.0,
            unit="°C",
        )

    packed = (raw_set_point & _PREDICTION_SET_POINT_MASK) | (
        (int(mode) & 0x03) << _PREDICTION_MODE_SHIFT
    )
    payload = bytes((packed & 0xFF, (packed >> 8) & 0xFF))
    return encode_frame(MessageType.SET_PREDICTION, payload)


def parse_set_prediction(payload: bytes) -> SetPredictionRequest:
    """Inverse of :func:`encode_set_prediction` payload — used in tests."""
    if len(payload) != 2:
        raise ProtocolError(
            f"expected 2-byte payload, got {len(payload)}",
            where="parse_set_prediction",
        )
    packed = payload[0] | (payload[1] << 8)
    raw_set_point = packed & _PREDICTION_SET_POINT_MASK
    mode_raw = (packed >> _PREDICTION_MODE_SHIFT) & 0x03
    return SetPredictionRequest(
        set_point_c=raw_set_point / 10.0,
        mode=PredictionMode(mode_raw),
    )


# --- Set Probe High/Low Alarms -------------------------------------------


def encode_set_alarms(alarms: tuple[SensorAlarm, ...]) -> bytes:
    """Encode a ``Set Probe High/Low Alarms (0x0B)`` UART frame.

    Takes 11 :class:`SensorAlarm` records (one per sensor: T1..T8, then
    virtual_core, virtual_surface, virtual_ambient). Each
    :class:`AlarmStatus` carries its own threshold; this encoder validates
    every threshold against [-20, 250] °C and **hard-rejects** any
    out-of-range value with :class:`OutOfRangeError`, emitting zero bytes.

    Wire format: 22 bytes high alarms then 22 bytes low alarms (matches
    the Probe Status notification's alarm sub-section). Total payload =
    44 bytes; full frame including header is 50 bytes.
    """
    if len(alarms) != 11:
        raise ProtocolError(
            f"expected 11 sensor alarms, got {len(alarms)}",
            where="encode_set_alarms",
        )

    # Validate ALL thresholds before emitting any bytes. Plan rule: hard
    # reject, no partial state. We accept thresholds with set=False since
    # the user may be clearing the slot — but the temperature value still
    # has to be within the wire range.
    for idx, sensor in enumerate(alarms):
        for which, slot in (("high", sensor.high), ("low", sensor.low)):
            if not (SET_ALARMS_TEMP_MIN_C <= slot.temperature_c <= SET_ALARMS_TEMP_MAX_C):
                raise OutOfRangeError(
                    f"alarms[{idx}].{which}.temperature_c",
                    float(slot.temperature_c),
                    low=SET_ALARMS_TEMP_MIN_C,
                    high=SET_ALARMS_TEMP_MAX_C,
                    unit="°C",
                )

    high_block = b"".join(encode_alarm_status(s.high) for s in alarms)
    low_block = b"".join(encode_alarm_status(s.low) for s in alarms)
    payload = high_block + low_block
    return encode_frame(MessageType.SET_PROBE_HIGH_LOW_ALARM, payload)


def empty_alarm_status() -> AlarmStatus:
    """Convenience constructor for an unset alarm slot at -20 °C (wire min)."""
    return AlarmStatus(set=False, tripped=False, alarming=False, temperature_c=-20.0)


def empty_sensor_alarms() -> tuple[SensorAlarm, ...]:
    """Convenience: 11 sensors x default unset alarm pair, for tests / fixtures."""
    return tuple(
        SensorAlarm(high=empty_alarm_status(), low=empty_alarm_status()) for _ in range(11)
    )


# --- Read Session Information --------------------------------------------


def encode_read_session_information() -> bytes:
    """Encode a ``Read Session Information (0x03)`` UART frame (empty payload).

    The response carries the probe's current 32-bit ``session_id``, which
    U4's supervisor reads on every (re)connect so the cook segmenter can
    detect battery-swap session boundaries (see plan §U4 Approach).
    """
    return encode_frame(MessageType.READ_SESSION_INFO, b"")


# --- Generic response decode --------------------------------------------


def parse_response(data: bytes) -> UartFrame:
    """Decode any UART response frame to its message type + payload.

    Thin wrapper over :func:`decode_frame` exported here so callers
    importing from :mod:`meat_mcp.ble.commands` don't need to also
    import the lower-level uart module. CRC validation is enforced —
    callers see :class:`CrcError` (from :mod:`meat_mcp.ble.errors`) on
    wire corruption.
    """
    return decode_frame(data)


__all__ = [
    "HEADER_BYTES",
    "SET_ALARMS_TEMP_MAX_C",
    "SET_ALARMS_TEMP_MIN_C",
    "SET_PREDICTION_TEMP_MAX_C",
    "SET_PREDICTION_TEMP_MIN_C",
    "SetPredictionRequest",
    "empty_alarm_status",
    "empty_sensor_alarms",
    "encode_read_session_information",
    "encode_set_alarms",
    "encode_set_prediction",
    "parse_response",
    "parse_set_prediction",
]
