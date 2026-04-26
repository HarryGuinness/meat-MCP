"""Pure-Python BLE protocol parsers and UART command encoders for Combustion.

This package is **bytes-in / typed-records-out**: there is no BLE I/O here.
Radio handling lives in U4's daemon. This split keeps the protocol layer:

- Cheap to test (just hand-crafted byte sequences in fixtures).
- Replayable (fuzz a fixture, compare to a reference parser).
- Reusable from a non-BLE adapter (the v0.2 plan considers a node bridge).

Public surface:

Parsers (bytes -> typed dataclass):
    :func:`parse_advertisement` — 25-byte vendor-`0x09C7` advertisement payload.
    :func:`parse_probe_status` — 76-byte GATT Probe Status notification.
    :func:`parse_probe_temperatures` — 13-byte packed T1-T8 unpacker.
    :func:`parse_prediction_status` — 7-byte prediction status block.
    :func:`parse_alarm_array` — 22-byte high- or low-alarm array (11 sensors).

Encoders (typed inputs -> bytes):
    :func:`encode_set_prediction` — `Set Prediction (0x05)` UART frame.
    :func:`encode_set_alarms` — `Set Probe High/Low Alarms (0x0B)` UART frame.
    :func:`encode_read_session_information` — `Read Session Information (0x03)`.

Errors:
    :class:`ProtocolError` — base for parse failures (length mismatch,
        unknown enum encoding handled gracefully via fall-through).
    :class:`OutOfRangeError` — encoder input outside the user-safety bounds
        documented in the plan (load-bearing security finding ADV-3:
        silent clamps are exactly what an LLM ignores).
    :class:`CrcError` — UART frame CRC mismatch.

Naming conventions follow the iOS SDK (cooking, not "warming"; mode names
match `PredictionMode` cases) so cross-referencing the upstream Combustion
codebases is unambiguous.
"""

from __future__ import annotations

from meat_mcp.ble.advertisement import (
    AdvertisementPayload,
    BatteryStatus,
    ProbeColor,
    ProbeMode,
    VirtualSensors,
    parse_advertisement,
)
from meat_mcp.ble.alarms import AlarmStatus, SensorAlarm, parse_alarm_array
from meat_mcp.ble.commands import (
    encode_read_session_information,
    encode_set_alarms,
    encode_set_prediction,
)
from meat_mcp.ble.errors import CrcError, OutOfRangeError, ProtocolError
from meat_mcp.ble.prediction import (
    PredictionMode,
    PredictionState,
    PredictionStatus,
    PredictionType,
    parse_prediction_status,
)
from meat_mcp.ble.probe_status import ProbeStatus, parse_probe_status
from meat_mcp.ble.probe_temperatures import (
    ProbeTemperatures,
    parse_probe_temperatures,
)
from meat_mcp.ble.uart import (
    MessageType,
    UartFrame,
    crc16_ccitt,
    decode_frame,
    encode_frame,
)

__all__ = [
    "AdvertisementPayload",
    "AlarmStatus",
    "BatteryStatus",
    "CrcError",
    "MessageType",
    "OutOfRangeError",
    "PredictionMode",
    "PredictionState",
    "PredictionStatus",
    "PredictionType",
    "ProbeColor",
    "ProbeMode",
    "ProbeStatus",
    "ProbeTemperatures",
    "ProtocolError",
    "SensorAlarm",
    "UartFrame",
    "VirtualSensors",
    "crc16_ccitt",
    "decode_frame",
    "encode_frame",
    "encode_read_session_information",
    "encode_set_alarms",
    "encode_set_prediction",
    "parse_advertisement",
    "parse_alarm_array",
    "parse_prediction_status",
    "parse_probe_status",
    "parse_probe_temperatures",
]
