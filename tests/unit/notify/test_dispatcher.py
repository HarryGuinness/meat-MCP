"""Tests for the dedup + fan-out + isolation behaviour of RealDispatcher."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from meat_mcp.notify.dispatcher import RealDispatcher
from meat_mcp.storage import Event, Repository, now_ms


@dataclass
class _RecordingChannel:
    """Channel adapter that records every event it sees."""

    seen: list[Event] = field(default_factory=list)

    async def send(self, event: Event) -> None:
        self.seen.append(event)


@dataclass
class _ExplodingChannel:
    """Channel adapter that always raises — used for isolation tests."""

    error: str = "boom"
    call_count: int = 0

    async def send(self, _event: Event) -> None:
        self.call_count += 1
        raise RuntimeError(self.error)


def _event(
    *,
    cook_id: int | None,
    kind: str = "eta_milestone",
    value: float | None = 30.0,
    serial: str = "ABCDE1234",
) -> Event:
    return Event(
        probe_serial=serial,
        cook_id=cook_id,
        kind=kind,
        value=value,
        occurred_at_ms=now_ms(),
    )


async def test_dispatcher_fans_out_to_all_channels(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        cook_id = await repo.open_cook("ABCDE1234")
        ch_a = _RecordingChannel()
        ch_b = _RecordingChannel()
        dispatcher = RealDispatcher(repository=repo, channels=(ch_a, ch_b))

        await dispatcher.dispatch(_event(cook_id=cook_id, kind="target_reached", value=93.0))

        assert len(ch_a.seen) == 1
        assert len(ch_b.seen) == 1
        assert ch_a.seen[0].kind == "target_reached"
    finally:
        await repo.close()


async def test_dispatcher_dedups_repeat_events(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        cook_id = await repo.open_cook("ABCDE1234")
        ch = _RecordingChannel()
        dispatcher = RealDispatcher(repository=repo, channels=(ch,))

        # AE4 scenario: ETA milestone fires once across two samples that
        # both crossed the same threshold.
        await dispatcher.dispatch(_event(cook_id=cook_id, kind="eta_milestone", value=30.0))
        await dispatcher.dispatch(_event(cook_id=cook_id, kind="eta_milestone", value=30.0))

        assert len(ch.seen) == 1
    finally:
        await repo.close()


async def test_dispatcher_distinct_thresholds_dedup_separately(tmp_path: Path) -> None:
    """30-min and 10-min milestones should both fire (different thresholds)."""
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        cook_id = await repo.open_cook("ABCDE1234")
        ch = _RecordingChannel()
        dispatcher = RealDispatcher(repository=repo, channels=(ch,))

        await dispatcher.dispatch(_event(cook_id=cook_id, kind="eta_milestone", value=30.0))
        await dispatcher.dispatch(_event(cook_id=cook_id, kind="eta_milestone", value=10.0))

        assert len(ch.seen) == 2
        thresholds = sorted(e.value for e in ch.seen if e.value is not None)
        assert thresholds == [10.0, 30.0]
    finally:
        await repo.close()


async def test_dispatcher_skips_events_without_cook_id(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        ch = _RecordingChannel()
        dispatcher = RealDispatcher(repository=repo, channels=(ch,))

        await dispatcher.dispatch(_event(cook_id=None, kind="disconnect", value=None))

        assert ch.seen == []
    finally:
        await repo.close()


async def test_dispatcher_isolates_failing_channel(tmp_path: Path) -> None:
    """A failing channel must not block sibling channels or propagate."""
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        cook_id = await repo.open_cook("ABCDE1234")
        boom = _ExplodingChannel()
        good = _RecordingChannel()
        dispatcher = RealDispatcher(repository=repo, channels=(boom, good))

        # Should not raise, even though one channel does.
        await dispatcher.dispatch(_event(cook_id=cook_id, kind="target_reached", value=93.0))

        assert boom.call_count == 1
        assert len(good.seen) == 1
    finally:
        await repo.close()


async def test_dispatcher_with_no_channels_is_noop(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        cook_id = await repo.open_cook("ABCDE1234")
        dispatcher = RealDispatcher(repository=repo, channels=())

        # Doesn't raise; dedup row still claimed.
        await dispatcher.dispatch(_event(cook_id=cook_id, kind="target_reached", value=93.0))
        # Second call is a dedup hit (silent skip).
        await dispatcher.dispatch(_event(cook_id=cook_id, kind="target_reached", value=93.0))
    finally:
        await repo.close()


async def test_dispatcher_disconnect_dedups_with_zero_threshold(tmp_path: Path) -> None:
    """Disconnect events use threshold=0.0 so re-disconnect bursts dedup."""
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        cook_id = await repo.open_cook("ABCDE1234")
        ch = _RecordingChannel()
        dispatcher = RealDispatcher(repository=repo, channels=(ch,))

        await dispatcher.dispatch(_event(cook_id=cook_id, kind="disconnect", value=None))
        await dispatcher.dispatch(_event(cook_id=cook_id, kind="disconnect", value=None))

        assert len(ch.seen) == 1
    finally:
        await repo.close()


async def test_dispatcher_alarm_high_and_low_dedup_separately(tmp_path: Path) -> None:
    """High and low alarms are different kinds — both should fire."""
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        cook_id = await repo.open_cook("ABCDE1234")
        ch = _RecordingChannel()
        dispatcher = RealDispatcher(repository=repo, channels=(ch,))

        await dispatcher.dispatch(_event(cook_id=cook_id, kind="alarm_trip_high", value=205.0))
        await dispatcher.dispatch(_event(cook_id=cook_id, kind="alarm_trip_low", value=10.0))

        assert {e.kind for e in ch.seen} == {"alarm_trip_high", "alarm_trip_low"}
    finally:
        await repo.close()


async def test_dispatcher_implements_event_dispatcher_protocol(tmp_path: Path) -> None:
    """RealDispatcher is structurally a EventDispatcher (sample-pipeline contract)."""
    from meat_mcp.daemon.sample_pipeline import EventDispatcher

    repo = await Repository.open(tmp_path / "meat.db")
    try:
        dispatcher: EventDispatcher = RealDispatcher(repository=repo, channels=())
        assert dispatcher is not None
    finally:
        await repo.close()
