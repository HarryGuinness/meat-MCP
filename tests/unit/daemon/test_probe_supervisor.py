"""Tests for the per-probe BLE supervisor's lifecycle."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

import pytest

from meat_mcp.ble import ProbeStatus
from meat_mcp.daemon.probe_supervisor import (
    PROBE_STATUS_CHAR_UUID,
    ProbeSupervisor,
)
from tests.fakes.ble import (
    MockBleakClient,
    fake_establish_connection,
    make_ble_device,
)


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class _StatusSink:
    """Records every status callback the supervisor emits."""

    seen: list[tuple[str, ProbeStatus, int, int]] = field(default_factory=list)

    async def __call__(self, serial: str, status: ProbeStatus, session_id: int, ts_ms: int) -> None:
        self.seen.append((serial, status, session_id, ts_ms))


def _build_probe_status_payload(
    *,
    sequence_min: int = 0,
    sequence_max: int = 1,
) -> bytes:
    """Build a minimal Probe Status notification payload.

    The U2 parser supports flexible 30..94 byte payloads; we send the smallest
    valid one (30 bytes covers Log Range + Raw Temps + Mode/ID + Battery+VS).
    """
    payload = bytearray(30)
    payload[0:4] = sequence_min.to_bytes(4, "little")
    payload[4:8] = sequence_max.to_bytes(4, "little")
    # Raw temps (13 bytes) at offset 8 — leave zero (parser tolerant)
    # Mode/ID byte at offset 21; Battery+VS at offset 22.
    return bytes(payload)


async def test_supervisor_connects_subscribes_and_forwards_status() -> None:
    sink = _StatusSink()
    sup = ProbeSupervisor(
        probe_serial="33221100",
        device=make_ble_device(),
        on_status=sink,
        now_ms_fn=_now_ms,
        client_factory=MockBleakClient,
        establish_connection_fn=fake_establish_connection,
    )
    await sup.start()
    try:
        # Wait briefly for the supervisor to drive its connect path and
        # subscribe — the fake connection completes immediately but the
        # post-connect setup runs in the supervisor task.
        for _ in range(40):
            client = sup._client
            if client is not None and PROBE_STATUS_CHAR_UUID.lower() in client.notify_handlers:
                break
            await asyncio.sleep(0.01)

        assert sup.is_connected
        assert sup.state.connection_state == "connected"
        # auto-session-id from the mock
        assert sup.state.last_session_id == 0xCAFE_F00D

        # Now emit a status notification.
        payload = _build_probe_status_payload(sequence_min=0, sequence_max=10)
        await sup._client.emit_status(payload)
        await asyncio.sleep(0)

        assert len(sink.seen) >= 1
        serial, status, session_id, _ts = sink.seen[-1]
        assert serial == "33221100"
        assert isinstance(status, ProbeStatus)
        assert session_id == 0xCAFE_F00D
    finally:
        await sup.stop()


async def test_supervisor_writes_uart_frames_and_records_them() -> None:
    """A UART write through the supervisor reaches the underlying client.

    Uses Read Session Info (opcode 0x03) because the mock auto-responds to
    that opcode, so write_uart's response wait completes promptly. The
    supervisor's bootstrap also issues this write — we verify a *second*
    one (re-issued via the public API) lands and round-trips.
    """
    from meat_mcp.ble.commands import encode_read_session_information

    sink = _StatusSink()
    sup = ProbeSupervisor(
        probe_serial="33221100",
        device=make_ble_device(),
        on_status=sink,
        now_ms_fn=_now_ms,
        client_factory=MockBleakClient,
        establish_connection_fn=fake_establish_connection,
    )
    await sup.start()
    try:
        for _ in range(40):
            if sup.is_connected:
                break
            await asyncio.sleep(0.01)

        assert sup.is_connected
        client = sup._client
        initial_writes = len(client.uart_writes)

        frame = encode_read_session_information()
        result = await sup.write_uart(frame)
        assert len(client.uart_writes) > initial_writes
        assert client.uart_writes[-1] == frame
        # The mock's auto-response carries the configured session ID.
        assert int.from_bytes(result.payload[:4], "little") == 0xCAFE_F00D
    finally:
        await sup.stop()


async def test_supervisor_stop_disconnects_cleanly() -> None:
    sink = _StatusSink()
    sup = ProbeSupervisor(
        probe_serial="33221100",
        device=make_ble_device(),
        on_status=sink,
        now_ms_fn=_now_ms,
        client_factory=MockBleakClient,
        establish_connection_fn=fake_establish_connection,
    )
    await sup.start()
    for _ in range(40):
        if sup.is_connected:
            break
        await asyncio.sleep(0.01)

    await sup.stop()
    assert not sup.is_connected
    assert sup.state.connection_state in {"stopped", "advertisement_only"}


async def test_disconnect_callback_drives_state_change() -> None:
    sink = _StatusSink()
    sup = ProbeSupervisor(
        probe_serial="33221100",
        device=make_ble_device(),
        on_status=sink,
        now_ms_fn=_now_ms,
        client_factory=MockBleakClient,
        establish_connection_fn=fake_establish_connection,
    )
    await sup.start()
    try:
        for _ in range(40):
            if sup.is_connected:
                break
            await asyncio.sleep(0.01)

        client = sup._client
        assert client is not None

        # Simulate a backend-driven disconnect.
        client.trigger_disconnect()
        # Let the supervisor task react.
        await asyncio.sleep(0)

        assert not sup.is_connected
    finally:
        await sup.stop()


async def test_write_uart_raises_when_not_connected() -> None:
    sink = _StatusSink()
    sup = ProbeSupervisor(
        probe_serial="33221100",
        device=make_ble_device(),
        on_status=sink,
        now_ms_fn=_now_ms,
        client_factory=MockBleakClient,
        establish_connection_fn=fake_establish_connection,
    )
    # Do NOT start the supervisor; is_connected is False.
    with pytest.raises(RuntimeError, match="not GATT-connected"):
        await sup.write_uart(b"\x00")
