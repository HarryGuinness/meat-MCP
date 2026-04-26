"""Error types for the BLE protocol layer.

Three loud failure modes, each with a distinct purpose:

- :class:`ProtocolError` — parser saw bytes it cannot interpret. Length too
  short, structural impossibility. The plan calls out: parsers must NEVER
  return ``None`` silently on malformed input — bug class is "alarm vanishes".
- :class:`OutOfRangeError` — encoder input outside the user-safety bounds.
  ADV-3 from the deepening pass: silent clamps in encoders are a security
  hazard because an LLM that asked for `set_target=500°C` and got back
  "ok" has been given a false negative on a guardrail. Hard reject; do not
  emit any bytes.
- :class:`CrcError` — UART frame failed CRC-16 validation. Indicates either
  wire corruption (radio retransmit) or a daemon-side framing bug.

All three subclass a common base so callers can ``except BleError`` if they
genuinely want to treat any protocol-layer failure identically (e.g. log and
drop the packet); but most call sites differentiate.
"""

from __future__ import annotations


class BleError(Exception):
    """Base for every loud protocol-layer failure."""


class ProtocolError(BleError):
    """Raised when bytes do not match the expected protocol structure.

    Carries a ``where`` field naming the parser that hit the error and an
    optional ``offset`` (byte index into the input) so log lines are
    debuggable without re-running with more verbosity.
    """

    def __init__(self, message: str, *, where: str = "", offset: int | None = None) -> None:
        self.where = where
        self.offset = offset
        if where and offset is not None:
            super().__init__(f"{where}@offset={offset}: {message}")
        elif where:
            super().__init__(f"{where}: {message}")
        else:
            super().__init__(message)


class OutOfRangeError(BleError):
    """Encoder input outside the documented user-safety bounds.

    The encoder MUST raise this and emit zero bytes. The plan's deepening
    pass (ADV-3) made silent clamps a regression-test failure: an LLM that
    asks for an out-of-range value must get a hard refusal, never a quiet
    truncation that succeeds.
    """

    def __init__(
        self,
        field: str,
        value: float,
        *,
        low: float,
        high: float,
        unit: str = "",
    ) -> None:
        self.field = field
        self.value = value
        self.low = low
        self.high = high
        self.unit = unit
        unit_str = f" {unit}" if unit else ""
        super().__init__(
            f"{field}={value}{unit_str} outside allowed range [{low}, {high}]{unit_str}"
        )


class CrcError(BleError):
    """UART frame failed CRC-16-CCITT validation.

    Carries both the computed and expected CRC so a wire trace can be
    distinguished from a parser bug at a glance.
    """

    def __init__(self, expected: int, computed: int) -> None:
        self.expected = expected
        self.computed = computed
        super().__init__(f"CRC mismatch: expected 0x{expected:04X}, computed 0x{computed:04X}")
