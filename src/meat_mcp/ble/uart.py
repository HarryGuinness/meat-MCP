"""UART framing: CRC-16-CCITT + 6-byte probe-direct header.

Frame layout (little-endian)::

      0..1   sync bytes        0xCA 0xFE
      2..3   CRC-16-CCITT      LE u16, computed over [4..]
      4      message type      one of :class:`MessageType`
      5      payload length    u8 — number of bytes after this header
      6..    payload           ``payload_len`` bytes

The CRC algorithm is **CRC-16-CCITT-FALSE**: polynomial ``0x1021``, initial
value ``0xFFFF``, no input or output reflection, no final XOR. The value
is stored little-endian (low byte first) at offsets 2-3. CRC input is the
concatenation of msg_type (1 byte) + payload_len (1 byte) + payload — so
the sync bytes and the CRC field itself are NOT included.

Why probe-direct only in v0.1
-----------------------------

The Combustion ecosystem also defines a 10-byte Meatnet UART header for
relay-node ("Display") forwarded messages. v0.1 only talks to probes
directly — see Scope Boundaries → Deferred to Follow-Up Work in the plan.
This module deliberately does NOT implement Meatnet framing; if the
daemon ever sees a Meatnet-prefixed frame, it should fail to decode here
rather than silently mis-attribute the response.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from meat_mcp.ble.errors import CrcError, ProtocolError

SYNC_BYTES = b"\xca\xfe"
HEADER_BYTES = 6  # sync(2) + CRC(2) + msg_type(1) + payload_len(1)
_CRC_POLY = 0x1021
_CRC_INIT = 0xFFFF


class MessageType(IntEnum):
    """UART message type byte (per Android ``MessageType.kt``).

    Only the v0.1 subset is enumerated explicitly; other values are
    accepted on decode (stored verbatim in :attr:`UartFrame.message_type`)
    so we don't crash on a probe firmware that adds a new opcode. Encoders
    constrain themselves to the documented v0.1 set.
    """

    SET_PROBE_ID = 0x01
    SET_PROBE_COLOR = 0x02
    READ_SESSION_INFO = 0x03
    PROBE_LOG = 0x04
    SET_PREDICTION = 0x05
    CONFIGURE_FOOD_SAFE = 0x07
    RESET_FOOD_SAFE = 0x08
    SET_POWER_MODE = 0x09
    RESET_PROBE = 0x0A
    SET_PROBE_HIGH_LOW_ALARM = 0x0B
    SILENCE_PROBE_ALARMS = 0x0C


def crc16_ccitt(data: bytes) -> int:
    """Compute CRC-16-CCITT-FALSE over ``data``.

    Implementation matches ``combustion-android-ble`` ``getCRC16CCITT``
    bit-for-bit: poly ``0x1021``, init ``0xFFFF``, no reflection, no
    final XOR. Returns a 16-bit unsigned int.
    """
    crc = _CRC_INIT
    for byte in data:
        for i in range(8):
            bit = (byte >> (7 - i)) & 0x01
            c15 = (crc >> 15) & 0x01
            crc = (crc << 1) & 0xFFFF
            if c15 ^ bit:
                crc ^= _CRC_POLY
    return crc & 0xFFFF


@dataclass(frozen=True)
class UartFrame:
    """Decoded probe-direct UART frame."""

    message_type: int
    payload: bytes


def encode_frame(message_type: int | MessageType, payload: bytes) -> bytes:
    """Wrap a payload in the 6-byte probe-direct UART header with CRC.

    ``payload`` is bounded at 255 bytes by the 1-byte length field; longer
    payloads raise :class:`ProtocolError`. The encoder also rejects negative
    or > 0xFF ``message_type`` values for the same reason.
    """
    if not 0 <= int(message_type) <= 0xFF:
        raise ProtocolError(
            f"message_type {message_type} not in [0, 255]",
            where="encode_frame",
        )
    if len(payload) > 0xFF:
        raise ProtocolError(
            f"payload too long: {len(payload)} > 255",
            where="encode_frame",
        )

    header_tail = bytes((int(message_type), len(payload)))
    crc_input = header_tail + payload
    crc = crc16_ccitt(crc_input)

    return SYNC_BYTES + crc.to_bytes(2, "little") + header_tail + payload


def decode_frame(data: bytes) -> UartFrame:
    """Decode a probe-direct UART frame.

    Validates sync bytes, length, and CRC. Raises :class:`ProtocolError`
    for structural issues and :class:`CrcError` for CRC mismatch — kept
    distinct because a CRC mismatch implies a wire-level event the daemon
    should log and retry, while a structural mismatch implies a parser
    bug the daemon should crash on.
    """
    if len(data) < HEADER_BYTES:
        raise ProtocolError(
            f"frame shorter than header: {len(data)} < {HEADER_BYTES}",
            where="decode_frame",
            offset=0,
        )
    if data[:2] != SYNC_BYTES:
        raise ProtocolError(
            f"bad sync bytes 0x{data[0]:02X}{data[1]:02X}, want 0xCAFE",
            where="decode_frame",
            offset=0,
        )

    expected_crc = int.from_bytes(data[2:4], "little")
    message_type = data[4]
    payload_len = data[5]

    total_expected = HEADER_BYTES + payload_len
    if len(data) < total_expected:
        raise ProtocolError(
            f"frame truncated: {len(data)} < expected {total_expected}",
            where="decode_frame",
            offset=len(data),
        )
    payload = bytes(data[HEADER_BYTES:total_expected])

    computed_crc = crc16_ccitt(bytes((message_type, payload_len)) + payload)
    if computed_crc != expected_crc:
        raise CrcError(expected=expected_crc, computed=computed_crc)

    return UartFrame(message_type=message_type, payload=payload)
