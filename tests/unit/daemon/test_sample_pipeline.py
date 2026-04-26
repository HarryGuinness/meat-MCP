"""Tests for the bounded async pipeline that persists samples + dispatches events."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from meat_mcp.daemon.sample_pipeline import (
    EventDispatcher,
    NullDispatcher,
    SampleEnvelope,
    SamplePipeline,
)
from meat_mcp.storage import (
    DedupKey,
    Event,
    Repository,
    Sample,
    now_ms,
)


@dataclass
class _RecordingDispatcher:
    """Implements the :class:`EventDispatcher` Protocol."""

    seen: list[Event] = field(default_factory=list)

    async def dispatch(self, event: Event) -> None:
        self.seen.append(event)


def _sample(seq: int, *, serial: str = "ABCD", session: int = 1) -> Sample:
    return Sample(
        probe_serial=serial,
        session_id=session,
        sequence_number=seq,
        sample_at_ms=now_ms(),
        cook_id=None,
        raw_temps_c=(50.0,) + (None,) * 7,
    )


async def test_pipeline_persists_envelope(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        pipeline = SamplePipeline(repository=repo)
        await pipeline.start()
        try:
            cook_id = await repo.open_cook("ABCD")
            envelope = SampleEnvelope(
                sample=_sample(1),
                events=(
                    Event(
                        probe_serial="ABCD",
                        cook_id=cook_id,
                        kind="eta_milestone",
                        value=30.0,
                        occurred_at_ms=now_ms(),
                    ),
                ),
                dedup_keys=(DedupKey(cook_id=cook_id, event_kind="eta_milestone", threshold=30.0),),
            )
            pipeline.enqueue(envelope)
            await asyncio.wait_for(pipeline.queue.join(), timeout=2.0)
        finally:
            await pipeline.stop(drain=False)
        stats = await repo.diagnose_stats()
        assert stats["samples"] == 1
        assert stats["events"] == 1
    finally:
        await repo.close()


async def test_pipeline_dispatches_after_commit(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        dispatcher = _RecordingDispatcher()
        pipeline = SamplePipeline(repository=repo, dispatcher=dispatcher)
        await pipeline.start()
        try:
            envelope = SampleEnvelope(
                sample=_sample(1),
                events=(
                    Event(
                        probe_serial="ABCD",
                        cook_id=None,
                        kind="cook_opened",
                        value=None,
                        occurred_at_ms=now_ms(),
                    ),
                ),
            )
            pipeline.enqueue(envelope)
            await asyncio.wait_for(pipeline.queue.join(), timeout=2.0)
        finally:
            await pipeline.stop(drain=False)
        assert len(dispatcher.seen) == 1
        assert dispatcher.seen[0].kind == "cook_opened"
    finally:
        await repo.close()


async def test_pipeline_drops_oldest_when_full(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        pipeline = SamplePipeline(repository=repo, maxsize=4)
        # Don't start the consumer — we want the queue to fill up.
        for i in range(8):
            pipeline.enqueue(SampleEnvelope(sample=_sample(i)))
        # 8 enqueues into a 4-deep queue — at least 4 oldest dropped.
        assert pipeline.dropped_samples >= 4
        assert pipeline.queue.qsize() == 4
        # Newest samples (4..7) are still there: drain and check seq numbers.
        seqs = []
        while not pipeline.queue.empty():
            env = pipeline.queue.get_nowait()
            seqs.append(env.sample.sequence_number)
            pipeline.queue.task_done()
        assert max(seqs) == 7
    finally:
        await repo.close()


async def test_pipeline_persistence_error_increments_counter(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        pipeline = SamplePipeline(repository=repo)

        # Replace the repo's record method with one that always raises.
        async def failing_record(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("simulated SQLite I/O error")

        pipeline.repository.record_sample_with_events = failing_record  # type: ignore[method-assign]
        await pipeline.start()
        try:
            for i in range(3):
                pipeline.enqueue(SampleEnvelope(sample=_sample(i)))
            await asyncio.wait_for(pipeline.queue.join(), timeout=2.0)
        finally:
            await pipeline.stop(drain=False)
        assert pipeline.persistence_error_count == 3
    finally:
        await repo.close()


async def test_pipeline_dispatch_error_does_not_crash_persister(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:

        class FlakyDispatcher:
            async def dispatch(self, _event: Event) -> None:
                raise RuntimeError("simulated webhook failure")

        pipeline = SamplePipeline(repository=repo, dispatcher=FlakyDispatcher())
        await pipeline.start()
        try:
            envelope = SampleEnvelope(
                sample=_sample(1),
                events=(
                    Event(
                        probe_serial="ABCD",
                        cook_id=None,
                        kind="cook_opened",
                        value=None,
                        occurred_at_ms=now_ms(),
                    ),
                ),
            )
            pipeline.enqueue(envelope)
            await asyncio.wait_for(pipeline.queue.join(), timeout=2.0)
        finally:
            await pipeline.stop(drain=False)
        assert pipeline.dispatch_error_count == 1
        # Sample still persisted.
        assert (await repo.diagnose_stats())["samples"] == 1
    finally:
        await repo.close()


async def test_pipeline_stats_reports_counters(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        pipeline = SamplePipeline(repository=repo, maxsize=8)
        stats = pipeline.stats()
        assert stats["queue_max"] == 8
        assert stats["dropped_samples"] == 0
        assert stats["persistence_error_count"] == 0
    finally:
        await repo.close()


async def test_null_dispatcher_is_a_noop() -> None:
    nd: EventDispatcher = NullDispatcher()
    await nd.dispatch(
        Event(
            probe_serial="ABCD",
            cook_id=None,
            kind="cook_opened",
            value=None,
            occurred_at_ms=now_ms(),
        )
    )


async def test_pipeline_drain_on_stop(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        pipeline = SamplePipeline(repository=repo)
        await pipeline.start()
        for i in range(5):
            pipeline.enqueue(SampleEnvelope(sample=_sample(i)))
        await pipeline.stop(drain=True, timeout=3.0)
        stats = await repo.diagnose_stats()
        assert stats["samples"] == 5
    finally:
        await repo.close()


async def test_pipeline_post_commit_hook_called(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        seen: list[SampleEnvelope] = []

        async def hook(env: SampleEnvelope) -> None:
            seen.append(env)

        pipeline = SamplePipeline(repository=repo, post_commit=hook)
        await pipeline.start()
        try:
            pipeline.enqueue(SampleEnvelope(sample=_sample(1)))
            await asyncio.wait_for(pipeline.queue.join(), timeout=2.0)
        finally:
            await pipeline.stop(drain=False)
        assert len(seen) == 1
    finally:
        await repo.close()


def test_event_dispatcher_protocol_is_structural() -> None:
    """Any class with an async ``dispatch`` matches the Protocol."""

    class Anon:
        async def dispatch(self, _event: Event) -> None:
            return None

    dispatcher: EventDispatcher = Anon()
    assert dispatcher is not None
