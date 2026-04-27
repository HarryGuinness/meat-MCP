"""Real notification dispatcher: dedup, fan-out, channel isolation.

Implements the
:class:`meat_mcp.daemon.sample_pipeline.EventDispatcher` Protocol that
the daemon's sample pipeline (U4) calls after each persisted sample. The
dispatcher's job is the three things the per-channel adapters can't do
on their own:

1. **Dedup.** A 30-min ETA milestone may be computed from samples
   carrying ETA values of 32 then 28 — both crossings should fire only
   one notification. Dedup is centralised on the
   ``notification_dedup`` SQLite table (U3) so it survives a daemon
   restart mid-cook.
2. **Fan-out.** The configured channels run concurrently via
   ``asyncio.gather(..., return_exceptions=True)`` so a slow webhook
   does not block a fast Notification Center pop.
3. **Isolation.** A failing channel (timeout, 5xx, broken subprocess)
   must never propagate or block siblings. Exceptions are collected via
   ``return_exceptions=True``, logged with the channel index, and
   discarded.

Events that carry no ``cook_id`` (e.g. early-discovery audit events)
have nowhere to anchor a dedup key — the dispatcher logs and skips them
rather than inventing a synthetic key that could collide cross-cook.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Protocol

from meat_mcp.storage import Event, Repository

_LOG = logging.getLogger(__name__)


class NotificationChannel(Protocol):
    """What every channel adapter implements.

    Adapters are kept narrow on purpose: ``send`` is the only contract.
    Per-channel rate limiting / connection lifetime is internal to the
    adapter; the dispatcher just calls ``send`` and waits.
    """

    async def send(self, event: Event) -> None: ...


def _threshold_for_dedup(event: Event) -> float:
    """Pick the dedup threshold for an event.

    Events that carry a meaningful threshold (milestone minutes, alarm
    temperature, target temperature) use ``event.value`` directly so two
    different milestones (30-min vs 10-min) get distinct dedup slots.
    Events that don't (disconnect, battery_low) use ``0.0`` — there's
    one dedup slot per (cook, kind), which is the desired behaviour:
    one disconnect notification per cook, not one per re-disconnect
    burst.
    """
    if event.value is None:
        return 0.0
    if event.kind in (
        "eta_milestone",
        "alarm_trip_high",
        "alarm_trip_low",
        "target_reached",
    ):
        return float(event.value)
    return 0.0


@dataclass
class RealDispatcher:
    """Dispatches events to a static set of channels.

    Construct with:

    - ``repository`` — the SQLite repository (U3); used for
      :meth:`Repository.try_register_dedup`.
    - ``channels`` — sequence of channel adapters. The dispatcher does
      not know or care what each one is; per-channel enable/disable is
      the caller's job (build only the adapters that should fire).
    """

    repository: Repository
    channels: tuple[NotificationChannel, ...]

    async def dispatch(self, event: Event) -> None:
        """Dedup, then fan out to all channels in parallel.

        Never raises — channel errors are logged via the
        ``return_exceptions=True`` pattern; dedup-claim failures (e.g. a
        SQLite I/O error) are also swallowed so a transient persister
        problem doesn't escalate into a sample-pipeline crash. The
        sample pipeline already has its own dispatch-error counter for
        cases where this method *does* propagate.
        """
        if event.cook_id is None:
            _LOG.debug(
                "dispatcher: skipping event with no cook_id (kind=%s)",
                event.kind,
            )
            return

        threshold = _threshold_for_dedup(event)
        try:
            claimed = await self.repository.try_register_dedup(event.cook_id, event.kind, threshold)
        except Exception as exc:
            _LOG.warning(
                "dispatcher: dedup claim failed (kind=%s): %s",
                event.kind,
                exc,
            )
            return

        if not claimed:
            _LOG.debug(
                "dispatcher: dedup hit, skipping (kind=%s threshold=%s)",
                event.kind,
                threshold,
            )
            return

        if not self.channels:
            return

        results = await asyncio.gather(
            *(channel.send(event) for channel in self.channels),
            return_exceptions=True,
        )
        for index, result in enumerate(results):
            if isinstance(result, BaseException):
                _LOG.warning(
                    "dispatcher: channel #%d failed (kind=%s): %s",
                    index,
                    event.kind,
                    result,
                )


__all__ = ["NotificationChannel", "RealDispatcher"]
