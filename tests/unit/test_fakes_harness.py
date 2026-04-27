"""Unit tests for the U8 mock-harness extensions.

Covers ``tests.fakes.cooks`` (magic-header validation, RAW rejection,
length-prefixed multi-frame loader, build helper) and
``tests.fakes.ble``'s ``replay_cook`` / ``expect_writes`` helpers.

The integration smoke test at the bottom of this module wires
:mod:`tests.fakes.cooks` and :mod:`tests.fakes.ble` together — loading
a named cook fixture and replaying it through a
:class:`MockBleakClient` — to prove the U8 pipeline actually composes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from meat_mcp.ble import encode_frame
from meat_mcp.ble.uart import MessageType
from tests.fakes.ble import MockBleakClient, expect_writes, replay_cook
from tests.fakes.cooks import (
    MAGIC_HEADER,
    RAW_HEADER,
    FixtureError,
    MissingMagicHeaderError,
    RawFixtureError,
    build_cook_fixture,
    load_cook,
    load_cook_frames,
)


def test_load_cook_strips_magic_header() -> None:
    """``brisket_short`` is a real on-disk fixture — verify body decoding."""
    body = load_cook("brisket_short")
    # The body should not start with the magic header (it was stripped).
    assert not body.startswith(MAGIC_HEADER)
    # And it must non-empty.
    assert body


def test_load_cook_frames_returns_expected_count() -> None:
    """``brisket_short`` carries 4 frames (advert + 3 Probe Status)."""
    frames = load_cook_frames("brisket_short")
    assert len(frames) == 4
    # First frame is advert-shaped: 25 bytes per the spec.
    assert len(frames[0]) == 25
    # Remaining frames are 30-byte Probe Status minimum-core payloads.
    for frame in frames[1:]:
        assert len(frame) == 30


def test_chicken_quick_has_two_frames() -> None:
    frames = load_cook_frames("chicken_quick")
    assert len(frames) == 2


def test_load_cook_raises_for_missing_file() -> None:
    with pytest.raises(FileNotFoundError):
        load_cook("definitely_not_a_real_fixture_name")


def test_load_cook_rejects_raw_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fixture marked RAW must refuse to load even if reachable."""
    # Redirect the loader to look at tmp_path.
    raw_path = tmp_path / "captured.bin"
    raw_path.write_bytes(RAW_HEADER + b"some raw payload")
    import tests.fakes.cooks as cooks_mod

    monkeypatch.setattr(cooks_mod, "_COOKS_DIR", tmp_path)
    with pytest.raises(RawFixtureError):
        load_cook("captured")


def test_load_cook_rejects_unknown_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fixture without any recognised magic must refuse to load."""
    bad = tmp_path / "untagged.bin"
    bad.write_bytes(b"no header here, just some bytes")
    import tests.fakes.cooks as cooks_mod

    monkeypatch.setattr(cooks_mod, "_COOKS_DIR", tmp_path)
    with pytest.raises(MissingMagicHeaderError):
        load_cook("untagged")


def test_load_cook_frames_rejects_truncated_length_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body that ends mid length-prefix raises FixtureError."""
    path = tmp_path / "truncated.bin"
    # Body has a single byte after the magic header — incomplete u16.
    path.write_bytes(MAGIC_HEADER + b"\x05")
    import tests.fakes.cooks as cooks_mod

    monkeypatch.setattr(cooks_mod, "_COOKS_DIR", tmp_path)
    with pytest.raises(FixtureError):
        load_cook_frames("truncated")


def test_load_cook_frames_rejects_truncated_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A length prefix that points past EOF raises FixtureError."""
    path = tmp_path / "shortpayload.bin"
    # Frame declares 10 bytes but only ships 3.
    path.write_bytes(MAGIC_HEADER + (10).to_bytes(2, "little") + b"abc")
    import tests.fakes.cooks as cooks_mod

    monkeypatch.setattr(cooks_mod, "_COOKS_DIR", tmp_path)
    with pytest.raises(FixtureError):
        load_cook_frames("shortpayload")


def test_build_cook_fixture_rejects_oversize_frame() -> None:
    with pytest.raises(ValueError):
        build_cook_fixture([b"x" * 0x10000])


def test_build_cook_fixture_round_trips_via_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """build → write → load_cook_frames recovers the exact frame list."""
    frames = [b"\x01\x02", b"\x03\x04\x05", b""]
    path = tmp_path / "rt.bin"
    path.write_bytes(build_cook_fixture(frames))
    import tests.fakes.cooks as cooks_mod

    monkeypatch.setattr(cooks_mod, "_COOKS_DIR", tmp_path)
    assert load_cook_frames("rt") == frames


# --- ble.replay_cook + expect_writes ----------------------------------


async def test_replay_cook_emits_each_frame_to_client() -> None:
    """``replay_cook`` should drive each frame through ``emit_status``."""
    client = MockBleakClient()
    received: list[bytes] = []

    async def handler(_uuid: str, payload: bytearray) -> None:
        received.append(bytes(payload))

    await client.connect()
    await client.start_notify("00000101-caab-3792-3d44-97ae51c1407a", handler)
    frames = [b"frame-a", b"frame-b", b"frame-c"]
    await replay_cook(client, frames)
    assert received == frames


async def test_expect_writes_passes_on_match() -> None:
    """When opcodes match in order, ``expect_writes`` is a no-op."""
    client = MockBleakClient(auto_session_id=None)
    await client.connect()
    # Hand-craft three writes with different opcodes (5, 11, 3).
    for opcode in (
        MessageType.SET_PREDICTION,
        MessageType.SET_PROBE_HIGH_LOW_ALARM,
        MessageType.READ_SESSION_INFO,
    ):
        frame = encode_frame(opcode, b"\x00")
        await client.write_gatt_char("uuid", frame)
    expect_writes(
        client,
        [
            MessageType.SET_PREDICTION,
            MessageType.SET_PROBE_HIGH_LOW_ALARM,
            MessageType.READ_SESSION_INFO,
        ],
    )


async def test_expect_writes_raises_on_mismatch() -> None:
    """A mismatched opcode order surfaces as AssertionError."""
    client = MockBleakClient(auto_session_id=None)
    await client.connect()
    await client.write_gatt_char("uuid", encode_frame(MessageType.SET_PREDICTION, b"\x00"))
    with pytest.raises(AssertionError):
        expect_writes(client, [MessageType.SET_PROBE_HIGH_LOW_ALARM])


# --- pipeline smoke: cooks loader → MockBleakClient → handler --------


async def test_cook_replay_pipeline_drives_handler() -> None:
    """Load a real fixture and replay it through MockBleakClient."""
    received: list[bytes] = []

    async def handler(_uuid: str, payload: bytearray) -> None:
        received.append(bytes(payload))

    client = MockBleakClient()
    await client.connect()
    await client.start_notify("00000101-caab-3792-3d44-97ae51c1407a", handler)
    frames = load_cook_frames("brisket_short")
    # Skip the advert (frame 0); replay the Probe Status frames.
    await replay_cook(client, frames[1:])
    assert len(received) == 3
    # Each Probe Status frame is 30 bytes (minimum-core).
    assert all(len(p) == 30 for p in received)
