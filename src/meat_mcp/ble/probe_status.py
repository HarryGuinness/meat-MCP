"""Probe Status GATT notification parser.

The Probe Status notification (notify on UUID
``00000101-CAAB-3792-3D44-97AE51C1407A``) is the heartbeat the daemon
consumes to drive sample storage, milestones, and alarms.

Layout (all little-endian)::

    offset  bytes  field
      0       4    minSequenceNumber                  (LE u32)
      4       4    maxSequenceNumber                  (LE u32)  -- 8 bytes log range
      8      13    temperatures (T1..T8 packed)
     21       1    Mode/ID byte (mode + color + probe-id)
     22       1    Battery + Virtual Sensors byte
     23       7    Prediction Status block            -- 30 bytes through here
     30      10    Food Safe Data
     40       8    Food Safe Status                   -- 48 bytes through here
     48       1    Overheating bitfield
     49       1    Thermometer Preferences            -- 50 bytes through here
     50      22    High Alarms (11 sensors x 2 bytes)
     72      22    Low Alarms                         -- 94 bytes total

Plan note: the plan document refers to the notification as "76-byte" with
the listed sections summing to 94. We follow the byte counts of the
upstream Android SDK (``ProbeStatus.kt``, MIT) which is the authoritative
description; the 76-figure in the plan appears to be a docs-side
arithmetic slip. The parser accepts the **30-byte minimum core** (per
iOS SDK behavior) and progressively decodes optional trailing fields if
present, so synthetic fixtures of either size parse cleanly.

What we deliberately don't do
-----------------------------

We don't apply the Android repeater-firmware overheat sanity check
(``OverheatingSensors.fromTemperatures``); that's a workaround for
firmware <=2.2.0 on relay nodes, and v0.1 only talks probe-direct.
Repeating the check would add a coupling between unrelated fields that
makes the parser harder to test in isolation.
"""

from __future__ import annotations

from dataclasses import dataclass

from meat_mcp.ble.advertisement import (
    BatteryStatus,
    ProbeColor,
    ProbeId,
    ProbeMode,
    VirtualSensors,
)
from meat_mcp.ble.alarms import (
    ALARM_ARRAY_BYTES,
    AlarmStatus,
    parse_alarm_array,
)
from meat_mcp.ble.errors import ProtocolError
from meat_mcp.ble.prediction import (
    PREDICTION_STATUS_BYTES,
    PredictionStatus,
    parse_prediction_status,
)
from meat_mcp.ble.probe_temperatures import (
    PROBE_TEMPERATURE_BYTES,
    ProbeTemperatures,
    parse_probe_temperatures,
)

# Byte offsets within the notification payload.
_OFF_MIN_SEQ = 0
_OFF_MAX_SEQ = 4
_OFF_TEMPS = 8
_OFF_MODE_ID = _OFF_TEMPS + PROBE_TEMPERATURE_BYTES  # 21
_OFF_BATTERY = 22
_OFF_PREDICTION = 23
_OFF_FOOD_SAFE_DATA = _OFF_PREDICTION + PREDICTION_STATUS_BYTES  # 30

_FOOD_SAFE_DATA_BYTES = 10
_FOOD_SAFE_STATUS_BYTES = 8

_OFF_FOOD_SAFE_STATUS = _OFF_FOOD_SAFE_DATA + _FOOD_SAFE_DATA_BYTES  # 40
_OFF_OVERHEATING = _OFF_FOOD_SAFE_STATUS + _FOOD_SAFE_STATUS_BYTES  # 48
_OFF_PREFERENCES = _OFF_OVERHEATING + 1  # 49
_OFF_HIGH_ALARMS = _OFF_PREFERENCES + 1  # 50
_OFF_LOW_ALARMS = _OFF_HIGH_ALARMS + ALARM_ARRAY_BYTES  # 72

# Minimum and maximum total sizes accepted by the parser.
PROBE_STATUS_MIN_BYTES = _OFF_FOOD_SAFE_DATA  # 30 (no food-safe / no alarms)
PROBE_STATUS_MAX_BYTES = _OFF_LOW_ALARMS + ALARM_ARRAY_BYTES  # 94


@dataclass(frozen=True)
class ProbeStatus:
    """Decoded Probe Status notification.

    The optional fields (food-safe blob, overheating, prefs, alarms) are
    ``None`` for short notifications (older firmwares). The plan's v0.1
    feature set only requires the always-present subset plus alarms; the
    others are stored as raw bytes/passthrough for v0.2's troubleshoot
    surface to consume without re-parsing the wire format.
    """

    min_sequence_number: int
    max_sequence_number: int
    temperatures: ProbeTemperatures
    mode: ProbeMode
    color: ProbeColor
    probe_id: ProbeId
    battery: BatteryStatus
    virtual_sensors: VirtualSensors
    prediction: PredictionStatus

    # Optional trailing sections (firmware-version dependent).
    food_safe_data: bytes | None = None
    food_safe_status: bytes | None = None
    overheating: tuple[bool, ...] | None = None
    preferences: int | None = None
    high_alarms: tuple[AlarmStatus, ...] | None = None
    low_alarms: tuple[AlarmStatus, ...] | None = None


def parse_probe_status(data: bytes) -> ProbeStatus:
    """Decode a Probe Status notification payload.

    Accepts any length in [30, 94] bytes (firmware variants progressively
    add trailing sections). Lengths outside that range raise
    :class:`ProtocolError`.
    """
    n = len(data)
    if n < PROBE_STATUS_MIN_BYTES or n > PROBE_STATUS_MAX_BYTES:
        raise ProtocolError(
            f"length {n} not in [{PROBE_STATUS_MIN_BYTES}, {PROBE_STATUS_MAX_BYTES}]",
            where="parse_probe_status",
            offset=0,
        )

    min_seq = int.from_bytes(data[_OFF_MIN_SEQ : _OFF_MIN_SEQ + 4], "little")
    max_seq = int.from_bytes(data[_OFF_MAX_SEQ : _OFF_MAX_SEQ + 4], "little")

    temperatures = parse_probe_temperatures(data[_OFF_TEMPS : _OFF_TEMPS + PROBE_TEMPERATURE_BYTES])

    mode_id_byte = data[_OFF_MODE_ID]
    mode = ProbeMode(mode_id_byte & 0x03)
    color = ProbeColor((mode_id_byte >> 2) & 0x07)
    probe_id = ProbeId((mode_id_byte >> 5) & 0x07)

    bv_byte = data[_OFF_BATTERY]
    battery = BatteryStatus(bv_byte & 0x01)
    virtual_sensors = VirtualSensors(
        virtual_core_index=(bv_byte >> 1) & 0x07,
        virtual_surface_index=(bv_byte >> 4) & 0x03,
        virtual_ambient_index=(bv_byte >> 6) & 0x03,
    )

    prediction = parse_prediction_status(
        data[_OFF_PREDICTION : _OFF_PREDICTION + PREDICTION_STATUS_BYTES]
    )

    food_safe_data: bytes | None = None
    food_safe_status: bytes | None = None
    overheating: tuple[bool, ...] | None = None
    preferences: int | None = None
    high_alarms: tuple[AlarmStatus, ...] | None = None
    low_alarms: tuple[AlarmStatus, ...] | None = None

    if n >= _OFF_FOOD_SAFE_STATUS:
        food_safe_data = bytes(data[_OFF_FOOD_SAFE_DATA:_OFF_FOOD_SAFE_STATUS])
    if n >= _OFF_OVERHEATING:
        food_safe_status = bytes(data[_OFF_FOOD_SAFE_STATUS:_OFF_OVERHEATING])
    if n >= _OFF_PREFERENCES:
        ob = data[_OFF_OVERHEATING]
        overheating = tuple(bool((ob >> i) & 0x01) for i in range(8))
    if n >= _OFF_HIGH_ALARMS:
        preferences = data[_OFF_PREFERENCES]
    if n >= _OFF_LOW_ALARMS:
        high_alarms = parse_alarm_array(
            data[_OFF_HIGH_ALARMS : _OFF_HIGH_ALARMS + ALARM_ARRAY_BYTES]
        )
    if n >= PROBE_STATUS_MAX_BYTES:
        low_alarms = parse_alarm_array(data[_OFF_LOW_ALARMS : _OFF_LOW_ALARMS + ALARM_ARRAY_BYTES])

    return ProbeStatus(
        min_sequence_number=min_seq,
        max_sequence_number=max_seq,
        temperatures=temperatures,
        mode=mode,
        color=color,
        probe_id=probe_id,
        battery=battery,
        virtual_sensors=virtual_sensors,
        prediction=prediction,
        food_safe_data=food_safe_data,
        food_safe_status=food_safe_status,
        overheating=overheating,
        preferences=preferences,
        high_alarms=high_alarms,
        low_alarms=low_alarms,
    )


def build_probe_status(
    *,
    min_sequence_number: int,
    max_sequence_number: int,
    temperatures: ProbeTemperatures,
    mode: ProbeMode = ProbeMode.NORMAL,
    color: ProbeColor = ProbeColor.COLOR_1,
    probe_id: ProbeId = ProbeId.ID_1,
    battery: BatteryStatus = BatteryStatus.OK,
    virtual_sensors: VirtualSensors | None = None,
    prediction: PredictionStatus | None = None,
    overheating: tuple[bool, ...] = (False,) * 8,
    preferences: int = 0,
    high_alarms: tuple[AlarmStatus, ...] | None = None,
    low_alarms: tuple[AlarmStatus, ...] | None = None,
) -> bytes:
    """Build a synthetic 94-byte Probe Status payload (used by fixtures).

    All sections are present and zero-filled if not provided. The food-safe
    blocks are zeroed because v0.1 doesn't consume them; tests assert they
    round-trip as raw bytes.
    """
    from meat_mcp.ble.alarms import encode_alarm_array
    from meat_mcp.ble.prediction import (
        PredictionMode,
        PredictionState,
        PredictionType,
        encode_prediction_status,
    )
    from meat_mcp.ble.probe_temperatures import encode_probe_temperatures

    if virtual_sensors is None:
        virtual_sensors = VirtualSensors(0, 3, 4)

    if prediction is None:
        prediction = PredictionStatus(
            state=PredictionState.PROBE_NOT_INSERTED,
            mode=PredictionMode.NONE,
            type=PredictionType.NONE,
            set_point_c=0.0,
            heat_start_c=0.0,
            eta_seconds=0,
            estimated_core_c=0.0,
        )

    out = bytearray(PROBE_STATUS_MAX_BYTES)
    out[_OFF_MIN_SEQ : _OFF_MIN_SEQ + 4] = (min_sequence_number & 0xFFFFFFFF).to_bytes(4, "little")
    out[_OFF_MAX_SEQ : _OFF_MAX_SEQ + 4] = (max_sequence_number & 0xFFFFFFFF).to_bytes(4, "little")
    out[_OFF_TEMPS : _OFF_TEMPS + PROBE_TEMPERATURE_BYTES] = encode_probe_temperatures(
        temperatures.values
    )
    out[_OFF_MODE_ID] = (
        (int(mode) & 0x03) | ((int(color) & 0x07) << 2) | ((int(probe_id) & 0x07) << 5)
    )
    out[_OFF_BATTERY] = (
        (int(battery) & 0x01)
        | ((virtual_sensors.virtual_core_index & 0x07) << 1)
        | ((virtual_sensors.virtual_surface_index & 0x03) << 4)
        | ((virtual_sensors.virtual_ambient_index & 0x03) << 6)
    )
    out[_OFF_PREDICTION : _OFF_PREDICTION + PREDICTION_STATUS_BYTES] = encode_prediction_status(
        prediction
    )
    # food-safe blocks zero-filled (already zero from bytearray init)

    overheating_byte = 0
    for i, bit in enumerate(overheating):
        if bit:
            overheating_byte |= 1 << i
    out[_OFF_OVERHEATING] = overheating_byte
    out[_OFF_PREFERENCES] = preferences & 0xFF

    if high_alarms is not None:
        out[_OFF_HIGH_ALARMS : _OFF_HIGH_ALARMS + ALARM_ARRAY_BYTES] = encode_alarm_array(
            high_alarms
        )
    if low_alarms is not None:
        out[_OFF_LOW_ALARMS : _OFF_LOW_ALARMS + ALARM_ARRAY_BYTES] = encode_alarm_array(low_alarms)

    return bytes(out)
