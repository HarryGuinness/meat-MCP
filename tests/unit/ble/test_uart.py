"""Tests for the UART framing layer (CRC + 6-byte probe-direct header)."""

from __future__ import annotations

import pytest

from meat_mcp.ble.errors import CrcError, ProtocolError
from meat_mcp.ble.uart import (
    HEADER_BYTES,
    SYNC_BYTES,
    MessageType,
    crc16_ccitt,
    decode_frame,
    encode_frame,
)


def test_crc_known_vector_zeros() -> None:
    # CRC-16-CCITT-FALSE of empty input is the init value 0xFFFF.
    assert crc16_ccitt(b"") == 0xFFFF


def test_crc_known_vector_single_byte() -> None:
    # CRC of a single 0x00 byte under poly 0x1021, init 0xFFFF: 0xE1F0.
    assert crc16_ccitt(b"\x00") == 0xE1F0


def test_crc_known_vector_string_123456789() -> None:
    # Standard test vector: CRC-16-CCITT-FALSE of "123456789" = 0x29B1.
    assert crc16_ccitt(b"123456789") == 0x29B1


def test_encode_frame_layout() -> None:
    payload = b"\x12\x34"
    frame = encode_frame(MessageType.SET_PREDICTION, payload)
    assert frame[:2] == SYNC_BYTES
    assert frame[4] == int(MessageType.SET_PREDICTION)
    assert frame[5] == len(payload)
    assert frame[HEADER_BYTES : HEADER_BYTES + len(payload)] == payload
    # CRC is over [msg_type, payload_len] || payload, stored LE at [2..4].
    expected_crc = crc16_ccitt(bytes((int(MessageType.SET_PREDICTION), len(payload))) + payload)
    assert int.from_bytes(frame[2:4], "little") == expected_crc


def test_round_trip_set_prediction() -> None:
    payload = b"\x45\x09"
    frame = encode_frame(MessageType.SET_PREDICTION, payload)
    decoded = decode_frame(frame)
    assert decoded.message_type == int(MessageType.SET_PREDICTION)
    assert decoded.payload == payload


def test_round_trip_empty_payload() -> None:
    frame = encode_frame(MessageType.READ_SESSION_INFO, b"")
    decoded = decode_frame(frame)
    assert decoded.message_type == int(MessageType.READ_SESSION_INFO)
    assert decoded.payload == b""
    assert len(frame) == HEADER_BYTES


def test_decode_bad_sync_raises() -> None:
    payload = b""
    frame = bytearray(encode_frame(MessageType.READ_SESSION_INFO, payload))
    frame[0] = 0x00  # corrupt sync byte
    with pytest.raises(ProtocolError):
        decode_frame(bytes(frame))


def test_decode_short_frame_raises() -> None:
    with pytest.raises(ProtocolError):
        decode_frame(b"\xca\xfe\x00")


def test_decode_truncated_payload_raises() -> None:
    frame = bytearray(encode_frame(MessageType.SET_PREDICTION, b"\x01\x02"))
    truncated = bytes(frame[:-1])
    with pytest.raises(ProtocolError):
        decode_frame(truncated)


def test_decode_bad_crc_raises_crc_error() -> None:
    frame = bytearray(encode_frame(MessageType.SET_PREDICTION, b"\x01\x02"))
    frame[2] ^= 0xFF  # corrupt the CRC field
    with pytest.raises(CrcError) as exc:
        decode_frame(bytes(frame))
    # Error carries both expected and computed for log diagnosis.
    assert exc.value.expected != exc.value.computed


def test_encode_payload_too_long_raises() -> None:
    with pytest.raises(ProtocolError):
        encode_frame(MessageType.SET_PREDICTION, b"\x00" * 256)


def test_encode_message_type_out_of_range_raises() -> None:
    with pytest.raises(ProtocolError):
        encode_frame(0x100, b"")  # > 255


def test_unknown_message_type_decodes() -> None:
    # Probe firmware that adds new opcodes shouldn't crash this layer.
    frame = encode_frame(0x7F, b"\xab")
    decoded = decode_frame(frame)
    assert decoded.message_type == 0x7F
    assert decoded.payload == b"\xab"
