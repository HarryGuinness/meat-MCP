"""13-byte packed T1-T8 temperature unpacker.

Conceptually ported from
``legrego/homeassistant-combustion``'s ``combustion_ble/probe_temperatures.py``
(MIT). Each of the eight thermistor channels is a 13-bit raw value packed
end-to-end across 13 bytes (8 * 13 = 104 bits). The reference implementation
reverses the byte order first, then bit-aligns the slices — we keep that
exact pattern so the bit math reads identically against the upstream source
when audited.

Conversion: ``°C = raw x 0.05 - 20.0``. Raw range is [0, 0x1FFF] which maps
to [-20.0 °C, +389.55 °C]. The probe documents Instant Read mode behavior:
T1 carries a valid sample and T2-T8 read raw=0 (= -20.0 °C). Callers that
treat -20.0 as a sentinel will misread Instant Read; we surface it as a
genuine temperature here and let the higher-level ``ModeId`` decide whether
to mask T2-T8 (see :func:`as_optional_in_instant_read`).
"""

from __future__ import annotations

from dataclasses import dataclass

from meat_mcp.ble.errors import ProtocolError

PROBE_TEMPERATURE_BYTES = 13
N_THERMISTORS = 8

# Raw -> °C: forward and inverse. Inverse is used in alarm encoders / tests
# so we don't have to re-derive 0.05 / -20.0 in three places.
_RAW_SCALE = 0.05
_RAW_OFFSET = -20.0


def _raw_to_c(raw: int) -> float:
    return float(raw) * _RAW_SCALE + _RAW_OFFSET


@dataclass(frozen=True)
class ProbeTemperatures:
    """Eight thermistor channels, T1 (deepest) through T8 (handle).

    ``values`` is exactly 8 entries, ordered T1..T8. Instant Read mode is
    NOT masked here — the parser does not know the probe mode. The
    advertisement / status parser strips T2..T8 to ``None`` when
    ``ProbeMode == InstantRead`` (see :mod:`meat_mcp.ble.advertisement`).
    """

    values: tuple[float, float, float, float, float, float, float, float]

    @property
    def t1(self) -> float:
        return self.values[0]

    @property
    def t8(self) -> float:
        return self.values[7]

    def as_optional_in_instant_read(self) -> tuple[float | None, ...]:
        """Return the tuple with T2..T8 nulled (Instant Read convention).

        Use this when the probe is in InstantRead mode: only T1 carries a
        valid reading; T2..T8 read raw=0 which decodes to a misleading
        -20.0 °C.
        """
        return (self.values[0], None, None, None, None, None, None, None)


def parse_probe_temperatures(data: bytes) -> ProbeTemperatures:
    """Unpack a 13-byte temperature payload into 8 °C values.

    Raises :class:`ProtocolError` if ``data`` is not exactly 13 bytes; in
    contrast to the reference Python parser we refuse to silently truncate
    or pad. The plan's correctness rule: never return ``None`` silently on
    malformed input.
    """
    if len(data) != PROBE_TEMPERATURE_BYTES:
        raise ProtocolError(
            f"expected {PROBE_TEMPERATURE_BYTES} bytes, got {len(data)}",
            where="parse_probe_temperatures",
            offset=0,
        )

    # Mirrors `from_raw_data` in the reference: reverse, then bit-slice.
    # Keeping the same shifts/masks lets us diff side-by-side against
    # the upstream MIT-licensed source if a wire-format question ever comes up.
    b = list(data)
    b.reverse()

    raw: list[int] = []
    raw.insert(0, ((b[0] & 0xFF) << 5) | ((b[1] & 0xF8) >> 3))
    raw.insert(0, ((b[1] & 0x07) << 10) | ((b[2] & 0xFF) << 2) | ((b[3] & 0xC0) >> 6))
    raw.insert(0, ((b[3] & 0x3F) << 7) | ((b[4] & 0xFE) >> 1))
    raw.insert(0, ((b[4] & 0x01) << 12) | ((b[5] & 0xFF) << 4) | ((b[6] & 0xF0) >> 4))
    raw.insert(0, ((b[6] & 0x0F) << 9) | ((b[7] & 0xFF) << 1) | ((b[8] & 0x80) >> 7))
    raw.insert(0, ((b[8] & 0x7F) << 6) | ((b[9] & 0xFC) >> 2))
    raw.insert(0, ((b[9] & 0x03) << 11) | ((b[10] & 0xFF) << 3) | ((b[11] & 0xE0) >> 5))
    raw.insert(0, ((b[11] & 0x1F) << 8) | (b[12] & 0xFF))

    if len(raw) != N_THERMISTORS:  # pragma: no cover - defensive; bit math is fixed.
        raise ProtocolError(
            f"unpacker produced {len(raw)} values (expected {N_THERMISTORS})",
            where="parse_probe_temperatures",
        )

    values = tuple(_raw_to_c(r) for r in raw)
    return ProbeTemperatures(values=values)  # type: ignore[arg-type]


def encode_probe_temperatures(values: tuple[float, ...]) -> bytes:
    """Inverse of :func:`parse_probe_temperatures` — pack 8 °C values.

    Used by tests to round-trip synthetic fixtures; not part of the public
    re-export surface because the daemon never encodes thermistor frames
    (the probe is the producer). Keeping this here rather than in the
    test file keeps the bit math co-located with its inverse.
    """
    if len(values) != N_THERMISTORS:
        raise ProtocolError(
            f"expected {N_THERMISTORS} values, got {len(values)}",
            where="encode_probe_temperatures",
        )
    raws: list[int] = []
    for v in values:
        r = round((v - _RAW_OFFSET) / _RAW_SCALE)
        if not 0 <= r <= 0x1FFF:
            raise ProtocolError(
                f"value {v}°C out of encodable range",
                where="encode_probe_temperatures",
            )
        raws.append(r)

    # Inverse of the reference algorithm. The unpacker indexes a *reversed*
    # 13-byte array; we build the reversed buffer first, then reverse to
    # match wire order. Each raw value spans 13 bits across 1-2 bytes of
    # the reversed array.
    rev = bytearray(PROBE_TEMPERATURE_BYTES)
    # raw is T1..T8; the reference inserts at position 0 in reverse order, so
    # the first insert (last raw-list entry) was the *last* temperature read.
    # That means the bit pattern starts from T8 in reversed-byte indexing.
    # Easier: just invert each line of the parser symbolically.
    t1, t2, t3, t4, t5, t6, t7, t8 = raws
    # Eq 1: t8 = ((b[0] & 0xFF) << 5) | ((b[1] & 0xF8) >> 3)
    rev[0] = (t8 >> 5) & 0xFF
    rev[1] = (rev[1] & 0x07) | ((t8 & 0x1F) << 3)
    # Eq 2: t7 = ((b[1] & 0x07) << 10) | ((b[2] & 0xFF) << 2) | ((b[3] & 0xC0) >> 6)
    rev[1] = (rev[1] & 0xF8) | ((t7 >> 10) & 0x07)
    rev[2] = (t7 >> 2) & 0xFF
    rev[3] = (rev[3] & 0x3F) | ((t7 & 0x03) << 6)
    # Eq 3: t6 = ((b[3] & 0x3F) << 7) | ((b[4] & 0xFE) >> 1)
    rev[3] = (rev[3] & 0xC0) | ((t6 >> 7) & 0x3F)
    rev[4] = (rev[4] & 0x01) | ((t6 & 0x7F) << 1)
    # Eq 4: t5 = ((b[4] & 0x01) << 12) | ((b[5] & 0xFF) << 4) | ((b[6] & 0xF0) >> 4)
    rev[4] = (rev[4] & 0xFE) | ((t5 >> 12) & 0x01)
    rev[5] = (t5 >> 4) & 0xFF
    rev[6] = (rev[6] & 0x0F) | ((t5 & 0x0F) << 4)
    # Eq 5: t4 = ((b[6] & 0x0F) << 9) | ((b[7] & 0xFF) << 1) | ((b[8] & 0x80) >> 7)
    rev[6] = (rev[6] & 0xF0) | ((t4 >> 9) & 0x0F)
    rev[7] = (t4 >> 1) & 0xFF
    rev[8] = (rev[8] & 0x7F) | ((t4 & 0x01) << 7)
    # Eq 6: t3 = ((b[8] & 0x7F) << 6) | ((b[9] & 0xFC) >> 2)
    rev[8] = (rev[8] & 0x80) | ((t3 >> 6) & 0x7F)
    rev[9] = (rev[9] & 0x03) | ((t3 & 0x3F) << 2)
    # Eq 7: t2 = ((b[9] & 0x03) << 11) | ((b[10] & 0xFF) << 3) | ((b[11] & 0xE0) >> 5)
    rev[9] = (rev[9] & 0xFC) | ((t2 >> 11) & 0x03)
    rev[10] = (t2 >> 3) & 0xFF
    rev[11] = (rev[11] & 0x1F) | ((t2 & 0x07) << 5)
    # Eq 8: t1 = ((b[11] & 0x1F) << 8) | (b[12] & 0xFF)
    rev[11] = (rev[11] & 0xE0) | ((t1 >> 8) & 0x1F)
    rev[12] = t1 & 0xFF

    rev.reverse()
    return bytes(rev)
