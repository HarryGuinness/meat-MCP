"""Tests for the repository's CRUD, multi-event commit boundary, and prune."""

from __future__ import annotations

from pathlib import Path

import pytest

from meat_mcp.storage import (
    ConfigError,
    Cook,
    DedupKey,
    Event,
    Probe,
    Repository,
    Sample,
    now_ms,
)


async def _open(tmp_path: Path) -> Repository:
    return await Repository.open(tmp_path / "meat.db")


def _sample(*, serial: str = "ABCD", session: int = 1, seq: int = 1, core: float = 67.3) -> Sample:
    return Sample(
        probe_serial=serial,
        session_id=session,
        sequence_number=seq,
        sample_at_ms=now_ms(),
        cook_id=None,
        virtual_core_c=core,
        virtual_surface_c=core - 5,
        virtual_ambient_c=120.0,
        raw_temps_c=(core,) + (None,) * 7,
        prediction_state=2,
        prediction_mode=1,
        prediction_type=1,
        set_point_c=93.3,
        eta_seconds=1800,
        estimated_core_c=core + 0.1,
        battery_low=False,
        rssi=-58,
        raw_blob=None,
    )


async def test_upsert_probe_and_get_probe_round_trip(tmp_path: Path) -> None:
    repo = await _open(tmp_path)
    try:
        probe = Probe(
            serial="ABCD",
            color="yellow",
            first_seen_ms=now_ms(),
            last_seen_ms=now_ms(),
            friendly_name="brisket-test",
        )
        await repo.upsert_probe(probe)
        got = await repo.get_probe("ABCD")
        assert got is not None
        assert got.serial == "ABCD"
        assert got.color == "yellow"
        assert got.friendly_name == "brisket-test"
    finally:
        await repo.close()


async def test_open_and_close_cook_lifecycle(tmp_path: Path) -> None:
    repo = await _open(tmp_path)
    try:
        cook_id = await repo.open_cook("ABCD", target_c=93.3)
        open_cook: Cook | None = await repo.get_open_cook("ABCD")
        assert open_cook is not None
        assert open_cook.id == cook_id
        assert open_cook.ended_at_ms is None
        assert open_cook.target_c == pytest.approx(93.3)

        await repo.close_cook(cook_id)
        assert await repo.get_open_cook("ABCD") is None
    finally:
        await repo.close()


async def test_record_sample_with_events_writes_all_three_in_one_txn(tmp_path: Path) -> None:
    repo = await _open(tmp_path)
    try:
        cook_id = await repo.open_cook("ABCD")
        sample = _sample(serial="ABCD", session=1, seq=10)
        events = [
            Event(
                probe_serial="ABCD",
                cook_id=cook_id,
                kind="eta_milestone",
                value=30.0,
                occurred_at_ms=sample.sample_at_ms,
            ),
            Event(
                probe_serial="ABCD",
                cook_id=cook_id,
                kind="alarm_trip_high",
                value=205.0,
                occurred_at_ms=sample.sample_at_ms,
            ),
        ]
        dedup = [
            DedupKey(cook_id=cook_id, event_kind="eta_milestone", threshold=30.0),
            DedupKey(cook_id=cook_id, event_kind="alarm_trip_high", threshold=205.0),
        ]

        await repo.record_sample_with_events(sample, events, dedup)

        round_trip = await repo.get_sample("ABCD", 1, 10)
        assert round_trip is not None
        assert round_trip.virtual_core_c == pytest.approx(67.3)

        stats = await repo.diagnose_stats()
        assert stats["samples"] == 1
        assert stats["events"] == 2

        # Dedup keys are claimed: re-attempting the 30-min milestone fails.
        again = await repo.try_register_dedup(cook_id, "eta_milestone", 30.0)
        assert again is False
    finally:
        await repo.close()


async def test_session_id_rollover_does_not_overwrite_prior_session(tmp_path: Path) -> None:
    """Battery swap: same probe, same sequence number, new session_id.

    Without ``session_id`` in the PK, ``INSERT OR IGNORE`` would silently no-op
    the second sample and we'd lose the new session's data. With it, both
    rows survive.
    """
    repo = await _open(tmp_path)
    try:
        first = _sample(serial="ABCD", session=1, seq=5, core=60.0)
        second = _sample(serial="ABCD", session=2, seq=5, core=72.0)

        await repo.record_sample_with_events(first)
        await repo.record_sample_with_events(second)

        a = await repo.get_sample("ABCD", 1, 5)
        b = await repo.get_sample("ABCD", 2, 5)
        assert a is not None and a.virtual_core_c == pytest.approx(60.0)
        assert b is not None and b.virtual_core_c == pytest.approx(72.0)
        assert await repo.count_samples() == 2
    finally:
        await repo.close()


async def test_duplicate_sample_in_same_session_is_a_no_op(tmp_path: Path) -> None:
    repo = await _open(tmp_path)
    try:
        s = _sample(serial="ABCD", session=1, seq=5, core=60.0)
        await repo.record_sample_with_events(s)
        # Re-record with a different core — INSERT OR IGNORE means the second
        # write silently no-ops, preserving the original.
        await repo.record_sample_with_events(_sample(serial="ABCD", session=1, seq=5, core=99.0))
        got = await repo.get_sample("ABCD", 1, 5)
        assert got is not None
        assert got.virtual_core_c == pytest.approx(60.0)
        assert await repo.count_samples() == 1
    finally:
        await repo.close()


async def test_duplicate_sample_does_not_block_event_write(tmp_path: Path) -> None:
    """A duplicated sample row must not cause the bundled events to be lost.

    This is the central correctness guarantee of ``record_sample_with_events``
    (see plan KTD: "events and dedup rows must commit even if the sample row
    is a duplicate"). Demonstrated here by replaying the same
    ``(probe, session, seq)`` with a new event attached.
    """
    repo = await _open(tmp_path)
    try:
        cook_id = await repo.open_cook("ABCD")
        s = _sample(serial="ABCD", session=1, seq=5)
        await repo.record_sample_with_events(s)

        replay = _sample(serial="ABCD", session=1, seq=5, core=99.9)
        late_event = Event(
            probe_serial="ABCD",
            cook_id=cook_id,
            kind="eta_milestone",
            value=10.0,
            occurred_at_ms=replay.sample_at_ms,
        )
        await repo.record_sample_with_events(replay, [late_event])

        stats = await repo.diagnose_stats()
        assert stats["samples"] == 1, "duplicate sample should have been ignored"
        assert stats["events"] == 1, "event bundled with duplicate sample must persist"
    finally:
        await repo.close()


async def test_try_register_dedup_is_atomic(tmp_path: Path) -> None:
    repo = await _open(tmp_path)
    try:
        cook_id = await repo.open_cook("ABCD")
        first = await repo.try_register_dedup(cook_id, "eta_milestone", 30.0)
        second = await repo.try_register_dedup(cook_id, "eta_milestone", 30.0)
        assert first is True
        assert second is False
        # Different threshold is independent.
        third = await repo.try_register_dedup(cook_id, "eta_milestone", 10.0)
        assert third is True
    finally:
        await repo.close()


async def test_mark_event_notified_flips_the_flag(tmp_path: Path) -> None:
    repo = await _open(tmp_path)
    try:
        cook_id = await repo.open_cook("ABCD")
        sample = _sample(serial="ABCD", session=1, seq=10)
        event = Event(
            probe_serial="ABCD",
            cook_id=cook_id,
            kind="eta_milestone",
            value=30.0,
            occurred_at_ms=sample.sample_at_ms,
        )
        await repo.record_sample_with_events(sample, [event])

        # Look up the auto-assigned event id.
        async with repo._conn.execute("SELECT id, notified FROM events") as cursor:
            row = await cursor.fetchone()
        assert row is not None
        event_id, notified = row
        assert notified == 0

        await repo.mark_event_notified(int(event_id))
        async with repo._conn.execute(
            "SELECT notified FROM events WHERE id = ?", (event_id,)
        ) as cursor:
            row = await cursor.fetchone()
        assert row is not None and row[0] == 1
    finally:
        await repo.close()


async def test_prune_older_than_rejects_zero_or_negative_retention(tmp_path: Path) -> None:
    repo = await _open(tmp_path)
    try:
        with pytest.raises(ConfigError):
            await repo.prune_older_than(0)
        with pytest.raises(ConfigError):
            await repo.prune_older_than(-1)
    finally:
        await repo.close()


async def test_prune_older_than_deletes_old_rows_in_batches(tmp_path: Path) -> None:
    repo = await _open(tmp_path)
    try:
        now = now_ms()
        ten_days = 10 * 86_400_000

        # Seed 25 old + 5 fresh samples spread across two sessions.
        for i in range(25):
            await repo.record_sample_with_events(
                Sample(
                    probe_serial="ABCD",
                    session_id=1,
                    sequence_number=i,
                    sample_at_ms=now - ten_days,
                    raw_temps_c=(50.0,) + (None,) * 7,
                ),
            )
        for i in range(5):
            await repo.record_sample_with_events(
                Sample(
                    probe_serial="ABCD",
                    session_id=2,
                    sequence_number=i,
                    sample_at_ms=now,
                    raw_temps_c=(60.0,) + (None,) * 7,
                ),
            )

        deleted = await repo.prune_older_than(retention_days=5, batch_size=7, now_ms_override=now)
        assert deleted == 25
        assert await repo.count_samples() == 5
    finally:
        await repo.close()
