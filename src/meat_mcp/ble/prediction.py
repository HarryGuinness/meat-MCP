"""7-byte Prediction Status parser + state/mode/type enums.

Bit layout (per ``combustion-ios-ble/PredictionStatus.swift::fromBytes``):

    byte 0:  [7..6 type | 5..4 mode | 3..0 state]
    bytes 1-2:  10-bit set point x0.1 °C
        rawSetPoint = (bytes[2] & 0x03) << 8 | bytes[1]
    bytes 2-3:  10-bit heat-start temperature x0.1 °C
        rawHeatStart = (bytes[3] & 0x0F) << 6 | (bytes[2] & 0xFC) >> 2
    bytes 3-5:  17-bit prediction value seconds
        seconds = (bytes[5] & 0x1F) << 12 | bytes[4] << 4 | (bytes[3] & 0xF0) >> 4
    bytes 5-6:  11-bit estimated core: raw x 0.1 - 20.0 °C
        rawCore = bytes[6] << 3 | (bytes[5] & 0xE0) >> 5

The plan instructs us to use **iOS SDK enum naming** (not the docs' "Warming"):
``PredictionState`` uses `cooking`, not "warming". This keeps cross-references
unambiguous when we audit against the upstream Swift / Kotlin codebases.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from meat_mcp.ble.errors import ProtocolError

PREDICTION_STATUS_BYTES = 7


class PredictionState(IntEnum):
    """Top-level state machine reported by the probe.

    Values 0x05..0x0E are documented as reserved by the firmware; we map
    them to :attr:`unknown` (0x0F) on parse rather than failing, matching
    iOS SDK behavior. ``unknown`` is also what the iOS code returns when
    the byte's raw value is outside the enum's defined cases — so a
    forward-compatible firmware bump will not break parse-and-store.
    """

    PROBE_NOT_INSERTED = 0x00
    PROBE_INSERTED = 0x01
    COOKING = 0x02
    PREDICTING = 0x03
    REMOVAL_PREDICTION_DONE = 0x04
    RESERVED_5 = 0x05
    RESERVED_6 = 0x06
    RESERVED_7 = 0x07
    RESERVED_8 = 0x08
    RESERVED_9 = 0x09
    RESERVED_10 = 0x0A
    RESERVED_11 = 0x0B
    RESERVED_12 = 0x0C
    RESERVED_13 = 0x0D
    RESERVED_14 = 0x0E
    UNKNOWN = 0x0F

    @classmethod
    def from_raw(cls, raw: int) -> PredictionState:
        try:
            return cls(raw & 0x0F)
        except ValueError:  # pragma: no cover - all 16 values are covered
            return cls.UNKNOWN


class PredictionMode(IntEnum):
    """What the probe is currently predicting (if anything)."""

    NONE = 0x00
    TIME_TO_REMOVAL = 0x01
    REMOVAL_AND_RESTING = 0x02
    RESERVED = 0x03

    @classmethod
    def from_raw(cls, raw: int) -> PredictionMode:
        try:
            return cls(raw & 0x03)
        except ValueError:  # pragma: no cover
            return cls.NONE


class PredictionType(IntEnum):
    """Sub-classification of the active prediction."""

    NONE = 0x00
    REMOVAL = 0x01
    RESTING = 0x02
    RESERVED = 0x03

    @classmethod
    def from_raw(cls, raw: int) -> PredictionType:
        try:
            return cls(raw & 0x03)
        except ValueError:  # pragma: no cover
            return cls.NONE


@dataclass(frozen=True)
class PredictionStatus:
    """Decoded 7-byte prediction status block.

    Field semantics:

    - :attr:`set_point_c`: target final temperature requested by the user.
    - :attr:`heat_start_c`: temperature at which the probe started its
      prediction model — used by Combustion's algorithm for ETA, exposed
      here for diagnostics rather than direct user-facing display.
    - :attr:`eta_seconds`: seconds-to-target as last computed. The plan's
      milestone notifications consume this directly (60/30/10 min).
    - :attr:`estimated_core_c`: probe's prediction of the deepest-tip
      temperature (more stable than T1 alone in the closing minutes).
    """

    state: PredictionState
    mode: PredictionMode
    type: PredictionType
    set_point_c: float
    heat_start_c: float
    eta_seconds: int
    estimated_core_c: float

    @property
    def has_active_prediction(self) -> bool:
        """True iff the probe is actively predicting an outcome.

        Used by U4's cook segmenter to decide whether milestone events
        even apply (no point firing 60-min warning when there's no ETA).
        """
        return self.mode != PredictionMode.NONE


def parse_prediction_status(data: bytes) -> PredictionStatus:
    """Decode a 7-byte prediction status block.

    Raises :class:`ProtocolError` on length mismatch — the probe's GATT
    notification has fixed-size sub-fields, and a length-short slice
    almost certainly indicates a parser-side offset bug we want to fail
    loudly on rather than silently fill defaults.
    """
    if len(data) != PREDICTION_STATUS_BYTES:
        raise ProtocolError(
            f"expected {PREDICTION_STATUS_BYTES} bytes, got {len(data)}",
            where="parse_prediction_status",
            offset=0,
        )

    b = data
    raw_state = b[0] & 0x0F
    raw_mode = (b[0] >> 4) & 0x03
    raw_type = (b[0] >> 6) & 0x03

    raw_set_point = ((b[2] & 0x03) << 8) | b[1]
    raw_heat_start = ((b[3] & 0x0F) << 6) | ((b[2] & 0xFC) >> 2)
    seconds = ((b[5] & 0x1F) << 12) | (b[4] << 4) | ((b[3] & 0xF0) >> 4)
    raw_core = (b[6] << 3) | ((b[5] & 0xE0) >> 5)

    return PredictionStatus(
        state=PredictionState.from_raw(raw_state),
        mode=PredictionMode.from_raw(raw_mode),
        type=PredictionType.from_raw(raw_type),
        set_point_c=raw_set_point * 0.1,
        heat_start_c=raw_heat_start * 0.1,
        eta_seconds=int(seconds),
        estimated_core_c=raw_core * 0.1 - 20.0,
    )


def encode_prediction_status(status: PredictionStatus) -> bytes:
    """Inverse of :func:`parse_prediction_status` — used by tests.

    Round-tripping a known struct through encode then decode is the test
    bar for "the bit math agrees with itself"; the probe's actual
    notification bytes are validated separately via captured fixtures.
    """
    raw_set_point = round(status.set_point_c / 0.1) & 0x3FF
    raw_heat_start = round(status.heat_start_c / 0.1) & 0x3FF
    seconds = int(status.eta_seconds) & 0x1FFFF
    raw_core = round((status.estimated_core_c + 20.0) / 0.1) & 0x7FF

    out = bytearray(PREDICTION_STATUS_BYTES)
    out[0] = (
        (int(status.state) & 0x0F)
        | ((int(status.mode) & 0x03) << 4)
        | ((int(status.type) & 0x03) << 6)
    )
    # set_point spans bytes 1-2 (low 8 bits in [1], top 2 bits in [2]&0x03)
    out[1] = raw_set_point & 0xFF
    out[2] = (raw_set_point >> 8) & 0x03
    # heat_start: top 4 bits in byte 3 low nibble, low 6 bits in byte 2 high 6
    out[2] |= (raw_heat_start & 0x3F) << 2
    out[3] = (raw_heat_start >> 6) & 0x0F
    # eta seconds (17 bits): low 4 bits in byte 3 high nibble, mid 8 in byte 4,
    # top 5 bits in byte 5 low 5
    out[3] |= (seconds & 0x0F) << 4
    out[4] = (seconds >> 4) & 0xFF
    out[5] = (seconds >> 12) & 0x1F
    # estimated core (11 bits): low 3 bits in byte 5 high 3, top 8 in byte 6
    out[5] |= (raw_core & 0x07) << 5
    out[6] = (raw_core >> 3) & 0xFF
    return bytes(out)
