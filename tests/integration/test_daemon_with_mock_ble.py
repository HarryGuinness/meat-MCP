"""Integration test: full daemon driven by mock BLE → SQLite → snapshot.

Replays a synthesized advertisement and a Probe Status notification through
the daemon's scanner → supervisor → segmenter → pipeline path, then verifies
that the SQLite database has the expected probe + sample rows and that the
in-memory snapshot reflects the last sample.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from meat_mcp.daemon import (
    Daemon,
    DaemonConfig,
    NullDispatcher,
)
from meat_mcp.daemon.probe_supervisor import ProbeSupervisor
from meat_mcp.daemon.scanner import VENDOR_ID_COMBUSTION
from meat_mcp.storage import Repository
from tests.fakes.ble import (
    MockBleakClient,
    MockBleakScanner,
    fake_establish_connection,
    make_advertisement_data,
    make_ble_device,
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _build_advert() -> bytes:
    body = bytearray(25)
    body[0:2] = VENDOR_ID_COMBUSTION.to_bytes(2, "little")
    body[2] = 0x00
    body[3:7] = b"\x00\x11\x22\x33"  # placeholder serial
    body[20] = 0x00  # mode = Normal
    body[21] = 0x00  # battery OK
    return bytes(body)


def _build_probe_status_payload() -> bytes:
    """30-byte Probe Status payload: log range + raw temps + mode + battery."""
    payload = bytearray(30)
    payload[0:4] = (0).to_bytes(4, "little")  # log min
    payload[4:8] = (5).to_bytes(4, "little")  # log max
    return bytes(payload)


async def test_daemon_processes_advert_and_status_through_full_stack(
    tmp_path: Path,
) -> None:
    """End-to-end: advertise → supervisor connects → notification → SQLite + snapshot."""

    repo = await Repository.open(tmp_path / "meat.db")
    try:
        cfg = DaemonConfig(
            storage_path=tmp_path / "meat.db",
            allow_writes=False,
        )

        # Capture the supervisors the daemon spawns so we can drive their
        # mock clients. The supervisor uses MockBleakClient via
        # fake_establish_connection.
        spawned: dict[str, ProbeSupervisor] = {}

        def supervisor_factory(**kwargs: Any) -> ProbeSupervisor:
            sup = ProbeSupervisor(
                client_factory=MockBleakClient,
                establish_connection_fn=fake_establish_connection,
                **kwargs,
            )
            spawned[sup.probe_serial] = sup
            return sup

        daemon = Daemon(
            repository=repo,
            config=cfg,
            dispatcher=NullDispatcher(),
            scanner_factory=lambda **kw: __import__(
                "meat_mcp.daemon.scanner", fromlist=["CombustionScanner"]
            ).CombustionScanner(scanner_factory=MockBleakScanner, **kw),
            supervisor_factory=supervisor_factory,
            now_ms_fn=_now_ms,
        )
        await daemon.start()
        try:
            # Drive a discovery through the scanner.
            advertisement = make_advertisement_data(
                manufacturer_payload=_build_advert(),
                rssi=-44,
            )
            device = make_ble_device(address="AA:BB:CC:DD:EE:01")
            assert daemon._scanner is not None
            inner = daemon._scanner._scanner
            assert isinstance(inner, MockBleakScanner)
            inner.replay([(device, advertisement)])

            # Wait for: supervisor spawned → connect → subscribe.
            for _ in range(60):
                if "33221100" in spawned and spawned["33221100"].is_connected:
                    break
                await asyncio.sleep(0.01)
            assert "33221100" in spawned
            sup = spawned["33221100"]
            assert sup.is_connected, "supervisor never reached connected state"

            # Emit a Probe Status notification through the mock client.
            client = sup._client
            assert client is not None
            await client.emit_status(_build_probe_status_payload())

            # Wait briefly for the pipeline to drain.
            for _ in range(60):
                if await repo.count_samples() > 0:
                    break
                await asyncio.sleep(0.01)

            # SQLite has the probe + at least one sample.
            stats = await repo.diagnose_stats()
            assert stats["probes"] >= 1
            assert stats["samples"] >= 1

            # In-memory snapshot reflects the discovery and the status update.
            snapshot = await daemon.get_status("33221100")
            assert snapshot.serial == "33221100"
            assert snapshot.session_id == 0xCAFE_F00D  # auto-session from mock
        finally:
            await daemon.stop()
    finally:
        await repo.close()
