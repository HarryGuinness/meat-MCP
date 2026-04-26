"""Cook segmentation state machine.

Per-probe state machine that turns a stream of parsed Probe Status
notifications + the probe's current ``session_id`` into ``cook_id`` boundaries.
A "cook" is the unit of user-perceived activity: probe-in-meat, with optional
prediction, ending when the probe is removed and stays out for >5 minutes.

Open rules (any one of):

- ``ProbeNotInserted -> ProbeInserted`` transition.
- ``session_id`` change after a (re)connect (battery swap; load-bearing for
  AE4-via-different-key).
- ``Set Prediction`` write following a sample whose state was
  ``RemovalPredictionDone`` (user reset target on the same physical cook).
- Explicit :meth:`request_reset` call (the manual recovery hatch surfaced
  via ``meat-mcp reset-cook``).

Close rule:

- ``ProbeNotInserted`` for >``not_inserted_close_seconds`` (default 300s).
  A brief sub-threshold pull-and-replace does NOT close.

Milestones:

- When ``eta_seconds`` first crosses below a configured threshold (default
  ``[60, 30, 10]`` minutes converted to seconds), emit one event per
  ``(cook_id, "eta_milestone", N_minutes)`` triplet. The ``Repository``'s
  dedup table is the persistent gate.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from meat_mcp.ble import (
    PredictionState,
    ProbeStatus,
)
from meat_mcp.storage import (
    DedupKey,
    Event,
    now_ms,
)

# Default milestones in minutes; the segmenter consumes seconds for direct
# comparison against ``eta_seconds`` from the probe.
DEFAULT_MILESTONES_MINUTES: tuple[int, ...] = (60, 30, 10)
DEFAULT_NOT_INSERTED_CLOSE_SECONDS = 300

# States that count as "actively cooking" — these never trigger a close.
ACTIVE_STATES: frozenset[PredictionState] = frozenset(
    {
        PredictionState.PROBE_INSERTED,
        PredictionState.COOKING,
        PredictionState.PREDICTING,
        PredictionState.REMOVAL_PREDICTION_DONE,
    }
)


@dataclass
class CookSegmenterDecision:
    """What the segmenter decided about one incoming sample.

    Attributes:
        cook_id: cook id to attach to the persisted sample (may be ``None``
            if no cook is open and one was not opened by this sample).
        events: derived events to write in the same transaction as the sample.
        dedup_keys: dedup rows to write in the same transaction.
        opened_cook: True iff this sample opened a new cook.
        closed_cook_id: id of the cook that was closed by this sample, if any.
    """

    cook_id: int | None
    events: tuple[Event, ...] = ()
    dedup_keys: tuple[DedupKey, ...] = ()
    opened_cook: bool = False
    closed_cook_id: int | None = None


@dataclass
class _ProbeCookState:
    """Per-probe segmenter state."""

    current_cook_id: int | None = None
    last_session_id: int | None = None
    last_state: PredictionState | None = None
    not_inserted_since_ms: int | None = None
    pending_set_prediction_after_done: bool = False
    fired_milestones: set[int] = field(default_factory=set)
    last_eta_seconds: int | None = None


# Type aliases for segmenter callbacks. They're async because the persistence
# layer is async; the segmenter is the orchestrator that calls them.
OpenCookFn = Callable[[str, int], Awaitable[int]]
CloseCookFn = Callable[[int, int], Awaitable[None]]
NowMsFn = Callable[[], int]


@dataclass
class CookSegmenter:
    """Async cook-boundary state machine.

    Constructed once by the daemon, reused for the daemon's lifetime. Each
    probe's state lives in :attr:`_state` keyed on the probe serial.

    The segmenter does NOT touch SQLite directly; it asks the caller to open
    or close a cook via injected async callbacks. This keeps the segmenter
    unit-testable without a database round-trip.
    """

    open_cook: OpenCookFn
    close_cook: CloseCookFn
    now_ms_fn: NowMsFn = field(default=now_ms)
    milestones_minutes: tuple[int, ...] = DEFAULT_MILESTONES_MINUTES
    not_inserted_close_seconds: int = DEFAULT_NOT_INSERTED_CLOSE_SECONDS
    _state: dict[str, _ProbeCookState] = field(default_factory=dict)

    def update_milestones(self, minutes: tuple[int, ...]) -> None:
        """Hot-reload the milestone thresholds (SIGHUP path)."""
        self.milestones_minutes = tuple(minutes)

    def update_close_seconds(self, seconds: int) -> None:
        """Hot-reload the not-inserted close threshold."""
        self.not_inserted_close_seconds = seconds

    def get_state(self, probe_serial: str) -> _ProbeCookState:
        return self._state.setdefault(probe_serial, _ProbeCookState())

    async def on_set_prediction(self, probe_serial: str) -> None:
        """Notify the segmenter that a Set Prediction write was issued.

        If the probe was last seen in ``RemovalPredictionDone``, the next
        sample will open a new cook (user changed target after hitting the
        first one — same physical cook, but a new logical one).
        """
        state = self.get_state(probe_serial)
        if state.last_state == PredictionState.REMOVAL_PREDICTION_DONE:
            state.pending_set_prediction_after_done = True

    async def request_reset(self, probe_serial: str) -> CookSegmenterDecision:
        """Manual reset: close any open cook, write the audit event, open a new one.

        Returns a decision the caller persists; the new cook is opened
        immediately rather than lazily so the next sample lands on it. The
        ``cook_reset_manual`` event row is the audit trail per the trust-
        boundary table.
        """
        state = self.get_state(probe_serial)
        ts = self.now_ms_fn()
        closed_id: int | None = None

        if state.current_cook_id is not None:
            closed_id = state.current_cook_id
            await self.close_cook(closed_id, ts)
            state.current_cook_id = None

        new_cook_id = await self.open_cook(probe_serial, ts)
        state.current_cook_id = new_cook_id
        state.fired_milestones.clear()
        state.last_eta_seconds = None
        state.not_inserted_since_ms = None
        state.pending_set_prediction_after_done = False

        events = (
            Event(
                probe_serial=probe_serial,
                cook_id=closed_id,
                kind="cook_reset_manual",
                value=None,
                occurred_at_ms=ts,
            ),
        )
        return CookSegmenterDecision(
            cook_id=new_cook_id,
            events=events,
            opened_cook=True,
            closed_cook_id=closed_id,
        )

    async def on_sample(
        self,
        probe_serial: str,
        status: ProbeStatus,
        session_id: int,
        sample_ts_ms: int | None = None,
    ) -> CookSegmenterDecision:
        """Process one sample. Open/close cooks and emit events as needed.

        Returns a :class:`CookSegmenterDecision` carrying the ``cook_id``
        the sample should be persisted with, plus any derived events and
        dedup keys to commit in the same transaction.
        """
        state = self.get_state(probe_serial)
        ts = sample_ts_ms if sample_ts_ms is not None else self.now_ms_fn()
        events: list[Event] = []
        dedup: list[DedupKey] = []
        opened = False
        closed_id: int | None = None

        prediction_state = status.prediction.state

        # --- close rule: not-inserted for > threshold -----------------
        if prediction_state == PredictionState.PROBE_NOT_INSERTED:
            if state.not_inserted_since_ms is None:
                state.not_inserted_since_ms = ts
            elif (
                state.current_cook_id is not None
                and (ts - state.not_inserted_since_ms) >= self.not_inserted_close_seconds * 1000
            ):
                closed_id = state.current_cook_id
                await self.close_cook(closed_id, ts)
                events.append(
                    Event(
                        probe_serial=probe_serial,
                        cook_id=closed_id,
                        kind="cook_closed",
                        value=None,
                        occurred_at_ms=ts,
                    )
                )
                state.current_cook_id = None
                state.fired_milestones.clear()
        else:
            # Probe is back in (or never out) — clear pending close.
            state.not_inserted_since_ms = None

        # --- open rules -----------------------------------------------
        should_open = False

        # Rule 1: ProbeNotInserted -> ProbeInserted transition.
        if (
            state.last_state == PredictionState.PROBE_NOT_INSERTED
            and prediction_state == PredictionState.PROBE_INSERTED
            and state.current_cook_id is None
        ):
            should_open = True

        # Rule 2: session_id change while in active state — battery swap or
        # similar mid-cook session rotation. Force-close any open cook.
        if (
            state.last_session_id is not None
            and session_id != state.last_session_id
            and prediction_state in ACTIVE_STATES
        ):
            if state.current_cook_id is not None:
                closed_id = state.current_cook_id
                await self.close_cook(closed_id, ts)
                events.append(
                    Event(
                        probe_serial=probe_serial,
                        cook_id=closed_id,
                        kind="cook_closed",
                        value=None,
                        occurred_at_ms=ts,
                    )
                )
                state.current_cook_id = None
                state.fired_milestones.clear()
            should_open = True

        # Rule 3: Set Prediction following RemovalPredictionDone.
        if (
            state.pending_set_prediction_after_done
            and prediction_state in ACTIVE_STATES
            and prediction_state != PredictionState.REMOVAL_PREDICTION_DONE
        ):
            if state.current_cook_id is not None:
                closed_id = state.current_cook_id
                await self.close_cook(closed_id, ts)
                events.append(
                    Event(
                        probe_serial=probe_serial,
                        cook_id=closed_id,
                        kind="cook_closed",
                        value=None,
                        occurred_at_ms=ts,
                    )
                )
                state.current_cook_id = None
                state.fired_milestones.clear()
            should_open = True
            state.pending_set_prediction_after_done = False

        # Rule 4: cold-start — first sample shows an active state and no cook
        # is open. This is the "daemon was started after the user inserted the
        # probe" path; without it samples persist with cook_id=NULL forever.
        if (
            state.current_cook_id is None
            and prediction_state in ACTIVE_STATES
            and state.last_state is None
        ):
            should_open = True

        if should_open:
            new_id = await self.open_cook(probe_serial, ts)
            state.current_cook_id = new_id
            state.fired_milestones.clear()
            state.last_eta_seconds = None
            opened = True
            events.append(
                Event(
                    probe_serial=probe_serial,
                    cook_id=new_id,
                    kind="cook_opened",
                    value=None,
                    occurred_at_ms=ts,
                )
            )

        # --- alarm trips ---------------------------------------------
        if status.high_alarms is not None and state.current_cook_id is not None:
            for alarm in status.high_alarms:
                if alarm.tripped:
                    events.append(
                        Event(
                            probe_serial=probe_serial,
                            cook_id=state.current_cook_id,
                            kind="alarm_trip_high",
                            value=alarm.temperature_c,
                            occurred_at_ms=ts,
                        )
                    )
        if status.low_alarms is not None and state.current_cook_id is not None:
            for alarm in status.low_alarms:
                if alarm.tripped:
                    events.append(
                        Event(
                            probe_serial=probe_serial,
                            cook_id=state.current_cook_id,
                            kind="alarm_trip_low",
                            value=alarm.temperature_c,
                            occurred_at_ms=ts,
                        )
                    )

        # --- milestones ----------------------------------------------
        eta_seconds = status.prediction.eta_seconds
        if (
            state.current_cook_id is not None
            and status.prediction.has_active_prediction
            and eta_seconds > 0
        ):
            for minutes in self.milestones_minutes:
                threshold_seconds = minutes * 60
                if minutes in state.fired_milestones:
                    continue
                # Only fire on a CROSS — the eta must have been above
                # threshold (or unknown) and now be at-or-below.
                prev = state.last_eta_seconds
                if (prev is None or prev > threshold_seconds) and eta_seconds <= threshold_seconds:
                    state.fired_milestones.add(minutes)
                    events.append(
                        Event(
                            probe_serial=probe_serial,
                            cook_id=state.current_cook_id,
                            kind="eta_milestone",
                            value=float(minutes),
                            occurred_at_ms=ts,
                        )
                    )
                    dedup.append(
                        DedupKey(
                            cook_id=state.current_cook_id,
                            event_kind="eta_milestone",
                            threshold=float(minutes),
                        )
                    )

        # --- bookkeeping ---------------------------------------------
        state.last_state = prediction_state
        state.last_session_id = session_id
        if status.prediction.has_active_prediction:
            state.last_eta_seconds = eta_seconds

        return CookSegmenterDecision(
            cook_id=state.current_cook_id,
            events=tuple(events),
            dedup_keys=tuple(dedup),
            opened_cook=opened,
            closed_cook_id=closed_id,
        )
