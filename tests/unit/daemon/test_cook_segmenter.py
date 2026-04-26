"""Tests for the cook-boundary state machine."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from meat_mcp.ble import (
    BatteryStatus,
    PredictionMode,
    PredictionState,
    PredictionStatus,
    PredictionType,
    ProbeColor,
    ProbeMode,
    ProbeStatus,
    ProbeTemperatures,
    VirtualSensors,
)
from meat_mcp.ble.advertisement import ProbeId
from meat_mcp.ble.alarms import AlarmStatus
from meat_mcp.daemon.cook_segmenter import CookSegmenter


@dataclass
class _Recorder:
    """Records open/close events from the segmenter."""

    next_id: int = 1
    opened: list[tuple[str, int, int]] = field(default_factory=list)
    closed: list[tuple[int, int]] = field(default_factory=list)
    now_ms: int = 1_000

    async def open_cook(self, probe_serial: str, ts_ms: int) -> int:
        cook_id = self.next_id
        self.next_id += 1
        self.opened.append((probe_serial, cook_id, ts_ms))
        return cook_id

    async def close_cook(self, cook_id: int, ts_ms: int) -> None:
        self.closed.append((cook_id, ts_ms))

    def now(self) -> int:
        return self.now_ms


def _temps(t1: float = 25.0) -> ProbeTemperatures:
    return ProbeTemperatures(values=(t1,) + (25.0,) * 7)


def _status(
    state: PredictionState,
    *,
    eta_seconds: int = 0,
    mode: PredictionMode = PredictionMode.NONE,
    pred_type: PredictionType = PredictionType.NONE,
    set_point_c: float = 70.0,
    high_alarms: tuple[AlarmStatus, ...] | None = None,
    low_alarms: tuple[AlarmStatus, ...] | None = None,
    max_seq: int = 1,
) -> ProbeStatus:
    pred = PredictionStatus(
        state=state,
        mode=mode,
        type=pred_type,
        set_point_c=set_point_c,
        heat_start_c=20.0,
        eta_seconds=eta_seconds,
        estimated_core_c=50.0,
    )
    return ProbeStatus(
        min_sequence_number=1,
        max_sequence_number=max_seq,
        temperatures=_temps(),
        mode=ProbeMode.NORMAL,
        color=ProbeColor.COLOR_1,
        probe_id=ProbeId.ID_1,
        battery=BatteryStatus.OK,
        virtual_sensors=VirtualSensors(0, 3, 4),
        prediction=pred,
        high_alarms=high_alarms,
        low_alarms=low_alarms,
    )


def _segmenter(recorder: _Recorder) -> CookSegmenter:
    return CookSegmenter(
        open_cook=recorder.open_cook,
        close_cook=recorder.close_cook,
        now_ms_fn=recorder.now,
    )


async def test_probe_inserted_opens_new_cook() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    # First sample: not inserted (sets baseline last_state).
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    assert seg.get_state("ABCD").current_cook_id is None

    # Insertion transition opens cook.
    decision = await seg.on_sample("ABCD", _status(PredictionState.PROBE_INSERTED), session_id=1)
    assert decision.opened_cook is True
    assert decision.cook_id == 1
    assert any(e.kind == "cook_opened" for e in decision.events)


async def test_first_sample_in_active_state_opens_cook_cold_start() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    # Daemon started with the probe already cooking — no prior NotInserted.
    decision = await seg.on_sample("ABCD", _status(PredictionState.COOKING), session_id=1)
    assert decision.opened_cook is True
    assert decision.cook_id == 1


async def test_brief_pull_under_5_minutes_does_not_close() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    rec.now_ms = 1_000
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_INSERTED), session_id=1)
    cook_id = seg.get_state("ABCD").current_cook_id
    assert cook_id is not None

    # Brief pull at +60s.
    rec.now_ms = 61_000
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    # Replace within 4 minutes.
    rec.now_ms = 61_000 + 240_000
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_INSERTED), session_id=1)

    assert rec.closed == []
    assert seg.get_state("ABCD").current_cook_id == cook_id


async def test_not_inserted_over_5_minutes_closes_cook() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    rec.now_ms = 0
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_INSERTED), session_id=1)
    cook_id = seg.get_state("ABCD").current_cook_id
    assert cook_id is not None

    # Probe pulled at t+10s.
    rec.now_ms = 10_000
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    # Still pulled at +5m1s — should close.
    rec.now_ms = 10_000 + 301_000
    decision = await seg.on_sample(
        "ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1
    )
    assert decision.closed_cook_id == cook_id
    assert any(e.kind == "cook_closed" for e in decision.events)
    assert seg.get_state("ABCD").current_cook_id is None


async def test_session_id_change_closes_and_opens_new_cook() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_INSERTED), session_id=1)
    cook_id = seg.get_state("ABCD").current_cook_id
    assert cook_id is not None

    # Battery swap: same active state, new session_id.
    decision = await seg.on_sample("ABCD", _status(PredictionState.COOKING), session_id=2)
    assert decision.closed_cook_id == cook_id
    assert decision.opened_cook is True
    assert decision.cook_id != cook_id


async def test_request_reset_closes_and_opens_with_audit_event() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_INSERTED), session_id=1)
    first_cook = seg.get_state("ABCD").current_cook_id
    assert first_cook is not None

    decision = await seg.request_reset("ABCD")
    assert decision.opened_cook is True
    assert decision.closed_cook_id == first_cook
    assert decision.cook_id is not None
    assert decision.cook_id != first_cook
    assert any(e.kind == "cook_reset_manual" for e in decision.events)


async def test_set_prediction_after_removal_done_opens_new_cook() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_INSERTED), session_id=1)
    first_cook = seg.get_state("ABCD").current_cook_id
    assert first_cook is not None

    # Reach RemovalPredictionDone, then user issues set_prediction.
    await seg.on_sample(
        "ABCD",
        _status(
            PredictionState.REMOVAL_PREDICTION_DONE,
            mode=PredictionMode.TIME_TO_REMOVAL,
        ),
        session_id=1,
    )
    await seg.on_set_prediction("ABCD")

    decision = await seg.on_sample(
        "ABCD",
        _status(
            PredictionState.PREDICTING,
            mode=PredictionMode.TIME_TO_REMOVAL,
            eta_seconds=1800,
        ),
        session_id=1,
    )
    assert decision.opened_cook is True
    assert decision.closed_cook_id == first_cook


async def test_milestone_cross_emits_one_event_per_threshold() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample(
        "ABCD",
        _status(
            PredictionState.PROBE_INSERTED,
            mode=PredictionMode.TIME_TO_REMOVAL,
            eta_seconds=3500,  # ~58.3 min — above 60-min threshold
        ),
        session_id=1,
    )

    # Sequence: 35, 32, 28, 25, 8 minutes.
    etas = [35 * 60, 32 * 60, 28 * 60, 25 * 60, 8 * 60]
    fired: list[float] = []
    for eta in etas:
        decision = await seg.on_sample(
            "ABCD",
            _status(
                PredictionState.PREDICTING,
                mode=PredictionMode.TIME_TO_REMOVAL,
                eta_seconds=eta,
            ),
            session_id=1,
        )
        for e in decision.events:
            if e.kind == "eta_milestone":
                assert e.value is not None
                fired.append(e.value)

    # 60-min was already crossed by the first PREDICTING sample (3500s < 3600s).
    # Then 30 and 10 fire across the descending ETAs.
    assert 30.0 in fired
    assert 10.0 in fired
    # No duplicates.
    assert len(fired) == len(set(fired))


async def test_milestone_only_fires_once_even_with_jitter() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample(
        "ABCD",
        _status(
            PredictionState.PROBE_INSERTED,
            mode=PredictionMode.TIME_TO_REMOVAL,
            eta_seconds=2000,
        ),
        session_id=1,
    )

    # ETA crosses 30 min (1800s) then jitters back up and re-crosses.
    fired = 0
    for eta in [1700, 1900, 1750, 1850, 1500]:
        d = await seg.on_sample(
            "ABCD",
            _status(
                PredictionState.PREDICTING,
                mode=PredictionMode.TIME_TO_REMOVAL,
                eta_seconds=eta,
            ),
            session_id=1,
        )
        fired += sum(1 for e in d.events if e.kind == "eta_milestone" and e.value == 30.0)
    assert fired == 1


async def test_alarm_trip_emits_event_in_same_decision() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_INSERTED), session_id=1)

    # 11 sensors, sensor[0] tripped.
    high_alarms = tuple(
        AlarmStatus(
            set=True, tripped=(i == 0), alarming=True, temperature_c=205.0 if i == 0 else 0.0
        )
        for i in range(11)
    )
    decision = await seg.on_sample(
        "ABCD",
        _status(PredictionState.COOKING, high_alarms=high_alarms),
        session_id=1,
    )
    assert any(e.kind == "alarm_trip_high" for e in decision.events)


async def test_alarm_and_milestone_in_same_sample_emits_both() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample(
        "ABCD",
        _status(
            PredictionState.PROBE_INSERTED,
            mode=PredictionMode.TIME_TO_REMOVAL,
            eta_seconds=4000,
        ),
        session_id=1,
    )
    high_alarms = tuple(
        AlarmStatus(
            set=True, tripped=(i == 0), alarming=True, temperature_c=205.0 if i == 0 else 0.0
        )
        for i in range(11)
    )
    decision = await seg.on_sample(
        "ABCD",
        _status(
            PredictionState.PREDICTING,
            mode=PredictionMode.TIME_TO_REMOVAL,
            eta_seconds=29 * 60,
            high_alarms=high_alarms,
        ),
        session_id=1,
    )
    kinds = {e.kind for e in decision.events}
    assert "eta_milestone" in kinds
    assert "alarm_trip_high" in kinds


async def test_update_milestones_hot_reload_changes_thresholds() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    seg.update_milestones((45, 15))
    assert seg.milestones_minutes == (45, 15)


async def test_update_close_seconds_hot_reload_changes_threshold() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    seg.update_close_seconds(120)
    assert seg.not_inserted_close_seconds == 120


async def test_no_milestone_when_prediction_inactive() -> None:
    """A probe in an active state but with no prediction mode shouldn't fire."""
    rec = _Recorder()
    seg = _segmenter(rec)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    decision = await seg.on_sample(
        "ABCD",
        _status(
            PredictionState.PROBE_INSERTED,
            mode=PredictionMode.NONE,
            eta_seconds=29 * 60,  # would cross 30-min if mode were active
        ),
        session_id=1,
    )
    assert not any(e.kind == "eta_milestone" for e in decision.events)


async def test_decision_contains_dedup_key_for_each_milestone() -> None:
    rec = _Recorder()
    seg = _segmenter(rec)
    await seg.on_sample("ABCD", _status(PredictionState.PROBE_NOT_INSERTED), session_id=1)
    await seg.on_sample(
        "ABCD",
        _status(
            PredictionState.PROBE_INSERTED,
            mode=PredictionMode.TIME_TO_REMOVAL,
            eta_seconds=4000,
        ),
        session_id=1,
    )
    decision = await seg.on_sample(
        "ABCD",
        _status(
            PredictionState.PREDICTING,
            mode=PredictionMode.TIME_TO_REMOVAL,
            eta_seconds=29 * 60,
        ),
        session_id=1,
    )
    milestones = [e for e in decision.events if e.kind == "eta_milestone"]
    assert len(decision.dedup_keys) == len(milestones)
    for ms_event, key in zip(milestones, decision.dedup_keys, strict=True):
        assert key.event_kind == "eta_milestone"
        assert pytest.approx(key.threshold) == ms_event.value
