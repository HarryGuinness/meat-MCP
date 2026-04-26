"""High/low alarm-array parser (and inverse encoder).

The probe reports alarms for **11 sensors** (T1..T8 plus virtual core,
surface, ambient). Each alarm slot is **2 bytes**, so a 22-byte block holds
all 11 high alarms (or all 11 low alarms). The Probe Status notification
contains both blocks: 22 bytes high then 22 bytes low (44 bytes total).

Bit layout per 2-byte slot, little-endian (per
``combustion-android-ble/HighLowAlarmStatus.kt`` and ``SensorTemperature.kt``)::

    raw16 = bytes[0] | (bytes[1] << 8)
    set      = bool(raw16 & 0x0001)   # bit 0
    tripped  = bool(raw16 & 0x0002)   # bit 1
    alarming = bool(raw16 & 0x0004)   # bit 2
    raw13    = (raw16 >> 3) & 0x1FFF  # bits 3..15, °C = raw x 0.1 - 20.0

The plan instructs: **use the ``tripped`` bit directly; do not re-derive
from temperatures.** Re-deriving introduces a race window where the daemon
sees a "tripped" temperature for one sample but the probe hasn't latched
the bit yet (or vice versa).
"""

from __future__ import annotations

from dataclasses import dataclass

from meat_mcp.ble.errors import ProtocolError

ALARM_ARRAY_BYTES = 22  # 11 sensors x 2 bytes per high or low array
ALARM_PAIR_BYTES = 44  # high (22) + low (22)
N_ALARM_SENSORS = 11
ALARM_SLOT_BYTES = 2


@dataclass(frozen=True)
class AlarmStatus:
    """One alarm slot: thresholds, plus three latched flags from the probe."""

    set: bool
    tripped: bool
    alarming: bool
    temperature_c: float


@dataclass(frozen=True)
class SensorAlarm:
    """High + low alarm pair for one logical sensor channel."""

    high: AlarmStatus
    low: AlarmStatus


def parse_alarm_array(data: bytes) -> tuple[AlarmStatus, ...]:
    """Decode 22 bytes (11 sensors x 2 bytes) into 11 :class:`AlarmStatus`.

    Used for both the high-alarm block and the low-alarm block; the caller
    decides which by where the slice came from in the Probe Status payload.
    Raises :class:`ProtocolError` on length mismatch.
    """
    if len(data) != ALARM_ARRAY_BYTES:
        raise ProtocolError(
            f"expected {ALARM_ARRAY_BYTES} bytes, got {len(data)}",
            where="parse_alarm_array",
            offset=0,
        )

    out: list[AlarmStatus] = []
    for i in range(N_ALARM_SENSORS):
        slot = data[i * ALARM_SLOT_BYTES : (i + 1) * ALARM_SLOT_BYTES]
        out.append(_decode_slot(slot))
    return tuple(out)


def parse_alarm_pair(data: bytes) -> tuple[SensorAlarm, ...]:
    """Decode the full 44-byte high+low alarm block from a Probe Status notification.

    Returns 11 :class:`SensorAlarm` records (one per sensor channel) with
    paired high and low thresholds, in the canonical order
    ``[T1, T2, T3, T4, T5, T6, T7, T8, virtual_core, virtual_surface, virtual_ambient]``.
    """
    if len(data) != ALARM_PAIR_BYTES:
        raise ProtocolError(
            f"expected {ALARM_PAIR_BYTES} bytes, got {len(data)}",
            where="parse_alarm_pair",
            offset=0,
        )
    highs = parse_alarm_array(data[:ALARM_ARRAY_BYTES])
    lows = parse_alarm_array(data[ALARM_ARRAY_BYTES:])
    return tuple(SensorAlarm(high=h, low=lo) for h, lo in zip(highs, lows, strict=True))


def encode_alarm_status(status: AlarmStatus) -> bytes:
    """Encode one alarm slot to its 2-byte wire form.

    NOT range-validated here — that gating happens in
    :func:`meat_mcp.ble.commands.encode_set_alarms` so the user-safety
    bounds [-20, 250] °C live in exactly one place. Internal callers
    (round-trip tests) need to encode arbitrary values for fixture work.
    """
    raw13 = round((status.temperature_c + 20.0) / 0.1)
    raw13 = max(0, min(0x1FFF, raw13))
    raw16 = (raw13 & 0x1FFF) << 3
    if status.set:
        raw16 |= 0x0001
    if status.tripped:
        raw16 |= 0x0002
    if status.alarming:
        raw16 |= 0x0004
    return bytes((raw16 & 0xFF, (raw16 >> 8) & 0xFF))


def encode_alarm_array(items: tuple[AlarmStatus, ...]) -> bytes:
    """Encode 11 alarm slots into a 22-byte block."""
    if len(items) != N_ALARM_SENSORS:
        raise ProtocolError(
            f"expected {N_ALARM_SENSORS} items, got {len(items)}",
            where="encode_alarm_array",
        )
    return b"".join(encode_alarm_status(s) for s in items)


def _decode_slot(slot: bytes) -> AlarmStatus:
    raw16 = slot[0] | (slot[1] << 8)
    raw13 = (raw16 >> 3) & 0x1FFF
    return AlarmStatus(
        set=bool(raw16 & 0x0001),
        tripped=bool(raw16 & 0x0002),
        alarming=bool(raw16 & 0x0004),
        temperature_c=raw13 * 0.1 - 20.0,
    )
