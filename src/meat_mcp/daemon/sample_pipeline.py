"""Bounded async pipeline: parsed Probe Status -> SQLite + dispatcher.

The pipeline is the seam between the radio-facing supervisors and the
synchronous-on-the-DB persistence layer. Single producer/consumer model
keeps it simple; the queue absorbs short bursts (one notification per second
per probe x N probes) so the persister doesn't have to keep up in real
time but also doesn't get unboundedly behind.

Backpressure policy
-------------------

When the queue fills (`maxsize=1000`), we **drop the oldest** rather than
the newest. Rationale: the most recent sample carries the most useful
state for live tools (`get_status`); an older one buys nothing if we're
already behind. We log a warning and bump :attr:`dropped_samples` so the
backlog is observable via ``diagnose_stats()``.

Persistence error counter
-------------------------

If ``record_sample_with_events`` raises, we log + bump
:attr:`persistence_error_count` rather than crashing the daemon. ADV-3
deepening note: a stuck daemon must not be silent. The counter surfaces
through ``diagnose_stats()`` so a stalled persister is visible.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from meat_mcp.storage import (
    DedupKey,
    Event,
    Repository,
    Sample,
)

_LOG = logging.getLogger(__name__)

DEFAULT_QUEUE_MAXSIZE = 1000


class EventDispatcher(Protocol):
    """Protocol the sample pipeline uses to forward persisted events.

    v0.1's default is :class:`NullDispatcher` (no-op). U5 will plug in a
    real dispatcher (ntfy + webhook + macOS); the daemon code stays the
    same.
    """

    async def dispatch(self, event: Event) -> None: ...


class NullDispatcher:
    """No-op dispatcher. The default until U5 wires real channels."""

    async def dispatch(self, event: Event) -> None:
        return None


@dataclass
class SampleEnvelope:
    """One unit of work the supervisor enqueues for the persister."""

    sample: Sample
    events: tuple[Event, ...] = ()
    dedup_keys: tuple[DedupKey, ...] = ()


# Async hook called after each successful commit + dispatch — the daemon
# uses it to mark events notified and update its in-memory snapshot. Kept
# as a callable to avoid coupling the pipeline to the Daemon class.
PostCommitHook = Callable[[SampleEnvelope], Awaitable[None]]


@dataclass
class SamplePipeline:
    """Bounded asyncio queue + persister task.

    Construct, then call :meth:`start` to spawn the persister task. Producers
    call :meth:`enqueue` (non-blocking — drops oldest under pressure).
    Shutdown is :meth:`stop`, which flushes the queue and joins the task.
    """

    repository: Repository
    dispatcher: EventDispatcher = field(default_factory=NullDispatcher)
    maxsize: int = DEFAULT_QUEUE_MAXSIZE
    post_commit: PostCommitHook | None = None
    queue: asyncio.Queue[SampleEnvelope] = field(init=False)
    dropped_samples: int = 0
    persistence_error_count: int = 0
    dispatch_error_count: int = 0
    _task: asyncio.Task[None] | None = field(default=None, init=False)
    _stopping: asyncio.Event = field(init=False)

    def __post_init__(self) -> None:
        self.queue = asyncio.Queue(maxsize=self.maxsize)
        self._stopping = asyncio.Event()

    def enqueue(self, envelope: SampleEnvelope) -> None:
        """Non-blocking enqueue. Drops oldest on overflow.

        Drops are logged (rate-limited by the logger) and counted via
        :attr:`dropped_samples`.
        """
        try:
            self.queue.put_nowait(envelope)
            return
        except asyncio.QueueFull:
            pass

        # Drop oldest, then enqueue the new one. The fall-through to a
        # second QueueFull would be a race with another producer; in that
        # case we drop the new sample rather than block.
        try:
            self.queue.get_nowait()
            self.dropped_samples += 1
            _LOG.warning(
                "sample queue full; dropped oldest (total dropped=%d)",
                self.dropped_samples,
            )
        except asyncio.QueueEmpty:  # pragma: no cover - racey edge
            pass

        try:
            self.queue.put_nowait(envelope)
        except asyncio.QueueFull:  # pragma: no cover - racey edge
            self.dropped_samples += 1

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="sample-pipeline")

    async def stop(self, *, drain: bool = True, timeout: float = 5.0) -> None:
        """Stop the persister.

        If ``drain`` is True (default), waits for the queue to empty before
        cancelling the task — ensures inflight samples land in SQLite.
        """
        self._stopping.set()
        if drain and self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(self.queue.join(), timeout=timeout)
            except TimeoutError:
                _LOG.warning(
                    "sample pipeline drain timed out after %.1fs (queue=%d)",
                    timeout,
                    self.queue.qsize(),
                )
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                envelope = await self.queue.get()
            except asyncio.CancelledError:
                break
            try:
                await self._handle(envelope)
            except Exception:  # pragma: no cover - safety net
                _LOG.exception("unhandled error in sample pipeline")
                self.persistence_error_count += 1
            finally:
                self.queue.task_done()

    async def _handle(self, envelope: SampleEnvelope) -> None:
        try:
            await self.repository.record_sample_with_events(
                envelope.sample,
                envelope.events,
                envelope.dedup_keys,
            )
        except Exception as exc:
            self.persistence_error_count += 1
            _LOG.warning(
                "persistence error (count=%d): %s",
                self.persistence_error_count,
                exc,
            )
            return

        # Post-commit hook (snapshot update + mark-notified) runs even if
        # dispatch fails — the dispatch step is best-effort.
        if self.post_commit is not None:
            try:
                await self.post_commit(envelope)
            except Exception:
                _LOG.exception("post-commit hook failed")

        for event in envelope.events:
            try:
                await self.dispatcher.dispatch(event)
            except Exception as exc:
                self.dispatch_error_count += 1
                _LOG.warning(
                    "dispatch error (count=%d): %s",
                    self.dispatch_error_count,
                    exc,
                )

    def stats(self) -> dict[str, int]:
        """Snapshot of pipeline counters (for ``diagnose_stats``)."""
        return {
            "queue_depth": self.queue.qsize(),
            "queue_max": self.maxsize,
            "dropped_samples": self.dropped_samples,
            "persistence_error_count": self.persistence_error_count,
            "dispatch_error_count": self.dispatch_error_count,
        }
