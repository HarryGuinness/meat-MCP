"""25-byte BLE advertisement payload parser.

Layout (little-endian throughout)::

    offset  bytes  field
      0..1    2    Vendor ID                (0x09C7, little-endian as wire)
      2       1    Product Type             (0=Probe, 1=Display, 2=ChargerProbe)
      3..6    4    Serial Number            (LE u32 -> hex string for storage)
      7..19  13    ProbeTemperatures        (T1..T8 packed)
      20      1    Mode/ID byte
      21      1    Battery + Virtual Sensors byte
      22      1    Hop Count
      23      1    Overheating Sensors      (bit per T1..T8)
      24      1    Preferences / reserved

The reference Python parser (``legrego/homeassistant-combustion``) treats
23 bytes as the minimum because its layout omits the post-hop diagnostic
bytes; the documentation `probe_ble_specification.rst` and the iOS SDK both
list overheating + preferences as part of the manufacturer payload, totaling
25 bytes. We accept exactly 25 bytes here and surface a clear
:class:`ProtocolError` for shorter inputs (the BLE stack hands us the
manufacturer-data slice already; we don't trim).

Vendor ID encoding subtlety
---------------------------

Bluetooth Manufacturer Specific Data is little-endian on the wire:
Combustion's vendor ID `0x09C7` arrives as bytes ``0xC7 0x09``. The
parser reconstructs the 16-bit value with that byte order — and the U4
scanner filter must match accordingly. Documenting it here so the
mismatch can't happen silently.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from meat_mcp.ble.errors import ProtocolError
from meat_mcp.ble.probe_temperatures import (
    PROBE_TEMPERATURE_BYTES,
    ProbeTemperatures,
    parse_probe_temperatures,
)

ADVERTISEMENT_BYTES = 25
VENDOR_ID_COMBUSTION = 0x09C7

# Documented byte offsets (sliced into named constants so the structure
# can be eyeballed against the wire spec without counting indices).
_OFF_VENDOR = 0
_OFF_PRODUCT_TYPE = 2
_OFF_SERIAL = 3
_OFF_TEMPERATURES = 7
_OFF_MODE_ID = _OFF_TEMPERATURES + PROBE_TEMPERATURE_BYTES  # 20
_OFF_BATTERY_VIRTUAL = 21
_OFF_HOP_COUNT = 22
_OFF_OVERHEATING = 23
_OFF_PREFERENCES = 24


class ProductType(IntEnum):
    PROBE = 0x00
    DISPLAY = 0x01
    CHARGER_PROBE = 0x02
    UNKNOWN = 0xFF

    @classmethod
    def from_raw(cls, raw: int) -> ProductType:
        try:
            return cls(raw)
        except ValueError:
            return cls.UNKNOWN


class ProbeMode(IntEnum):
    """Bottom 2 bits of byte 20 — the probe's operating mode."""

    NORMAL = 0x00
    INSTANT_READ = 0x01
    RESERVED = 0x02
    ERROR = 0x03


class ProbeColor(IntEnum):
    """Bits 2-4 of byte 20 — the probe's user-assigned color band."""

    COLOR_1 = 0x00
    COLOR_2 = 0x01
    COLOR_3 = 0x02
    COLOR_4 = 0x03
    COLOR_5 = 0x04
    COLOR_6 = 0x05
    COLOR_7 = 0x06
    COLOR_8 = 0x07


class ProbeId(IntEnum):
    """Bits 5-7 of byte 20 — the probe's user-assigned ID slot."""

    ID_1 = 0x00
    ID_2 = 0x01
    ID_3 = 0x02
    ID_4 = 0x03
    ID_5 = 0x04
    ID_6 = 0x05
    ID_7 = 0x06
    ID_8 = 0x07


class BatteryStatus(IntEnum):
    """Bit 0 of byte 21."""

    OK = 0x00
    LOW = 0x01


@dataclass(frozen=True)
class VirtualSensors:
    """Indices into T1..T8 for the three virtual readings.

    The probe's own algorithm picks whichever physical thermistor best
    represents core / surface / ambient given current heat distribution.
    These are 0-indexed (so ``virtual_core_index=0`` means T1).

    - core spans T1..T6 (3-bit, but plan says T1-T6 = 6 options).
    - surface spans T4..T7.
    - ambient spans T5..T8.

    The bit fields are 3 / 2 / 2 bits but only the documented index
    ranges are valid; values outside those ranges (which would imply a
    firmware change) are stored verbatim — the daemon doesn't make
    safety decisions on them, so loose-decoding is fine here.
    """

    virtual_core_index: int  # 0..5, mapped to T1..T6
    virtual_surface_index: int  # 0..3, mapped to T4..T7
    virtual_ambient_index: int  # 0..3, mapped to T5..T8


@dataclass(frozen=True)
class AdvertisementPayload:
    """Decoded 25-byte advertisement payload."""

    vendor_id: int
    product_type: ProductType
    serial: str  # 8-char uppercase hex of the LE u32 (canonical form)
    temperatures: ProbeTemperatures
    mode: ProbeMode
    color: ProbeColor
    probe_id: ProbeId
    battery: BatteryStatus
    virtual_sensors: VirtualSensors
    hop_count: int
    overheating: tuple[bool, bool, bool, bool, bool, bool, bool, bool]
    preferences: int


def parse_advertisement(data: bytes) -> AdvertisementPayload:
    """Parse a 25-byte advertisement payload.

    The vendor ID is validated against ``0x09C7`` — anything else is a
    malformed scan record. The ``serial`` is rendered as the canonical
    8-character uppercase hex form so it can be used directly as a
    primary key in the SQLite ``probes`` table.
    """
    if len(data) != ADVERTISEMENT_BYTES:
        raise ProtocolError(
            f"expected {ADVERTISEMENT_BYTES} bytes, got {len(data)}",
            where="parse_advertisement",
            offset=0,
        )

    vendor_id = int.from_bytes(data[_OFF_VENDOR : _OFF_VENDOR + 2], "little")
    if vendor_id != VENDOR_ID_COMBUSTION:
        raise ProtocolError(
            f"unexpected vendor ID 0x{vendor_id:04X}, want 0x{VENDOR_ID_COMBUSTION:04X}",
            where="parse_advertisement",
            offset=_OFF_VENDOR,
        )

    product_type = ProductType.from_raw(data[_OFF_PRODUCT_TYPE])

    serial_int = int.from_bytes(data[_OFF_SERIAL : _OFF_SERIAL + 4], "little")
    serial = f"{serial_int:08X}"

    temperatures = parse_probe_temperatures(
        data[_OFF_TEMPERATURES : _OFF_TEMPERATURES + PROBE_TEMPERATURE_BYTES]
    )

    mode_id_byte = data[_OFF_MODE_ID]
    mode = ProbeMode(mode_id_byte & 0x03)
    color = ProbeColor((mode_id_byte >> 2) & 0x07)
    probe_id = ProbeId((mode_id_byte >> 5) & 0x07)

    bv_byte = data[_OFF_BATTERY_VIRTUAL]
    battery = BatteryStatus(bv_byte & 0x01)
    virtual_sensors = VirtualSensors(
        virtual_core_index=(bv_byte >> 1) & 0x07,
        virtual_surface_index=(bv_byte >> 4) & 0x03,
        virtual_ambient_index=(bv_byte >> 6) & 0x03,
    )

    hop_count = data[_OFF_HOP_COUNT]
    overheating_byte = data[_OFF_OVERHEATING]
    overheating = tuple(bool((overheating_byte >> i) & 0x01) for i in range(8))
    preferences = data[_OFF_PREFERENCES]

    return AdvertisementPayload(
        vendor_id=vendor_id,
        product_type=product_type,
        serial=serial,
        temperatures=temperatures,
        mode=mode,
        color=color,
        probe_id=probe_id,
        battery=battery,
        virtual_sensors=virtual_sensors,
        hop_count=hop_count,
        overheating=overheating,  # type: ignore[arg-type]
        preferences=preferences,
    )


def build_advertisement(
    *,
    serial_hex: str,
    temperatures: ProbeTemperatures,
    mode: ProbeMode = ProbeMode.NORMAL,
    color: ProbeColor = ProbeColor.COLOR_1,
    probe_id: ProbeId = ProbeId.ID_1,
    battery: BatteryStatus = BatteryStatus.OK,
    virtual_sensors: VirtualSensors | None = None,
    hop_count: int = 0,
    overheating: tuple[bool, ...] = (False,) * 8,
    preferences: int = 0,
    product_type: ProductType = ProductType.PROBE,
) -> bytes:
    """Construct a 25-byte advertisement payload — used to build fixtures.

    Kept here (not under tests/) so the bit-packing inverse stays beside
    its parser; if the layout ever changes, both update in one diff.
    """
    from meat_mcp.ble.probe_temperatures import encode_probe_temperatures

    if virtual_sensors is None:
        virtual_sensors = VirtualSensors(0, 3, 4)

    if len(serial_hex) != 8:
        raise ProtocolError(
            f"serial_hex must be 8 hex chars, got {serial_hex!r}",
            where="build_advertisement",
        )
    if len(overheating) != 8:
        raise ProtocolError(
            f"overheating must have 8 entries, got {len(overheating)}",
            where="build_advertisement",
        )

    out = bytearray(ADVERTISEMENT_BYTES)
    out[_OFF_VENDOR : _OFF_VENDOR + 2] = VENDOR_ID_COMBUSTION.to_bytes(2, "little")
    out[_OFF_PRODUCT_TYPE] = int(product_type)
    serial_int = int(serial_hex, 16)
    out[_OFF_SERIAL : _OFF_SERIAL + 4] = serial_int.to_bytes(4, "little")
    out[_OFF_TEMPERATURES : _OFF_TEMPERATURES + PROBE_TEMPERATURE_BYTES] = (
        encode_probe_temperatures(temperatures.values)
    )
    out[_OFF_MODE_ID] = (
        (int(mode) & 0x03) | ((int(color) & 0x07) << 2) | ((int(probe_id) & 0x07) << 5)
    )
    out[_OFF_BATTERY_VIRTUAL] = (
        (int(battery) & 0x01)
        | ((virtual_sensors.virtual_core_index & 0x07) << 1)
        | ((virtual_sensors.virtual_surface_index & 0x03) << 4)
        | ((virtual_sensors.virtual_ambient_index & 0x03) << 6)
    )
    out[_OFF_HOP_COUNT] = hop_count & 0xFF
    overheating_byte = 0
    for i, bit in enumerate(overheating):
        if bit:
            overheating_byte |= 1 << i
    out[_OFF_OVERHEATING] = overheating_byte
    out[_OFF_PREFERENCES] = preferences & 0xFF
    return bytes(out)
