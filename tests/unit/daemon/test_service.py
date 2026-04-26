"""Tests for the top-level Daemon orchestration: list/get/write/reset/reload."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from meat_mcp.daemon import (
    Daemon,
    DaemonConfig,
    NullDispatcher,
    ProbeDisconnectedError,
    ProbeUnknownError,
    WriteDisabledError,
)
from meat_mcp.daemon.service import ProbeSnapshot
from meat_mcp.storage import Repository


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class _StubSupervisor:
    """Implements just the surface Daemon's write paths read."""

    probe_serial: str
    is_connected: bool = True
    writes: list[bytes] = field(default_factory=list)

    async def write_uart(self, frame: bytes) -> None:
        self.writes.append(frame)


def _make_daemon(repo: Repository, *, allow_writes: bool = True) -> Daemon:
    cfg = DaemonConfig(
        storage_path=Path("./meat.db"),
        allow_writes=allow_writes,
    )
    return Daemon(repository=repo, config=cfg, dispatcher=NullDispatcher())


async def test_list_probes_returns_empty_initially(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        daemon = _make_daemon(repo)
        assert await daemon.list_probes() == []
    finally:
        await repo.close()


async def test_get_status_raises_for_unknown_probe(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        daemon = _make_daemon(repo)
        with pytest.raises(ProbeUnknownError):
            await daemon.get_status("UNKNOWN")
    finally:
        await repo.close()


async def test_set_target_rejected_when_writes_disabled(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        daemon = _make_daemon(repo, allow_writes=False)
        # Even without a registered probe, the writes-disabled check fires
        # first (per the plan's defense-in-depth ordering).
        with pytest.raises(WriteDisabledError):
            await daemon.set_target("ABCD", 93.0)
    finally:
        await repo.close()


async def test_set_target_rejected_when_probe_unknown(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        daemon = _make_daemon(repo, allow_writes=True)
        with pytest.raises(ProbeUnknownError):
            await daemon.set_target("UNKNOWN", 93.0)
    finally:
        await repo.close()


async def test_set_target_rejected_when_probe_disconnected(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        daemon = _make_daemon(repo, allow_writes=True)
        sup = _StubSupervisor(probe_serial="ABCD", is_connected=False)
        daemon._supervisors["ABCD"] = sup  # type: ignore[assignment]
        daemon.snapshots["ABCD"] = ProbeSnapshot(serial="ABCD")
        with pytest.raises(ProbeDisconnectedError):
            await daemon.set_target("ABCD", 93.0)
        assert sup.writes == []  # never reached the supervisor
    finally:
        await repo.close()


async def test_set_target_writes_a_frame_when_connected(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        daemon = _make_daemon(repo, allow_writes=True)
        sup = _StubSupervisor(probe_serial="ABCD", is_connected=True)
        daemon._supervisors["ABCD"] = sup  # type: ignore[assignment]
        daemon.snapshots["ABCD"] = ProbeSnapshot(serial="ABCD")
        # The segmenter is normally created in start(); we don't need it for
        # this test (set_target only touches segmenter if it exists).
        await daemon.set_target("ABCD", 93.3)
        assert len(sup.writes) == 1
        # Frame starts with the 0xCA 0xFE sync from the UART encoder.
        assert sup.writes[0][:2] == b"\xca\xfe"
    finally:
        await repo.close()


async def test_apply_reload_returns_ignored_restart_only_fields(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        daemon = _make_daemon(repo)
        new_cfg = DaemonConfig(
            storage_path=Path("/elsewhere/meat.db"),  # restart-only
            retention_days=14,  # restart-only
            socket_path=Path("/elsewhere/meat.sock"),  # restart-only
            allow_writes=False,  # hot-reloadable
            milestones_minutes=(45, 15),  # hot-reloadable
            log_verbosity="DEBUG",  # hot-reloadable
            ntfy_topic="changed",  # restart-only
            webhook_url="https://changed.example",  # restart-only
        )
        ignored = daemon.apply_reload(new_cfg)
        # All five restart-only fields differ from defaults → all ignored.
        assert set(ignored) == {
            "storage_path",
            "retention_days",
            "socket_path",
            "ntfy_topic",
            "webhook_url",
        }
        # Hot-reloadable subset took effect.
        assert daemon.config.allow_writes is False
        assert daemon.config.milestones_minutes == (45, 15)
        assert daemon.config.log_verbosity == "DEBUG"
        # Restart-only fields were preserved.
        assert daemon.config.storage_path == Path("./meat.db")
        assert daemon.config.retention_days == 30
    finally:
        await repo.close()


async def test_diagnose_stats_includes_probe_count_and_repo_stats(
    tmp_path: Path,
) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        daemon = _make_daemon(repo)
        stats = await daemon.diagnose_stats()
        # Repo stats are present.
        for key in ("probes", "samples", "events", "open_cooks"):
            assert key in stats
        assert stats["probes"] == 0  # daemon hasn't started any supervisors
        assert "uptime_ms" in stats
        assert "ignored_reload_fields" in stats
    finally:
        await repo.close()
