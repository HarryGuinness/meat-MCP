"""Top-level asyncio daemon service.

The :class:`Daemon` class is the unit U6 (MCP server) and U9 (Unix socket
server) attach to. It does NOT bind a Unix socket — that's U9's concern.
What it DOES expose is an in-process async API surface
(:meth:`list_probes`, :meth:`get_status`, :meth:`set_target`, etc.) that
U9's RPC layer translates over the wire.

Lifecycle (Lynn Root's "Graceful Shutdowns with asyncio" pattern):

- :meth:`Daemon.run` installs SIGTERM/SIGINT handlers that set a stop event.
- The signal handler cancels non-current tasks, gathers them with
  ``return_exceptions=True``, and disconnects each probe cleanly.
- SIGHUP triggers :meth:`apply_reload` on the hot-reloadable config subset;
  restart-only fields are logged-and-ignored.

In-memory snapshot
------------------

Every parsed Probe Status notification updates :attr:`snapshots[serial]`.
Read-only callers (`get_status`, `list_probes`) read from the snapshot
cache — they NEVER block on BLE. R6 from the plan.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from meat_mcp.ble import (
    PredictionMode,
    PredictionState,
    ProbeStatus,
    SensorAlarm,
    encode_set_alarms,
    encode_set_prediction,
)
from meat_mcp.ble.commands import empty_sensor_alarms
from meat_mcp.daemon.cook_segmenter import CookSegmenter
from meat_mcp.daemon.probe_supervisor import ProbeSupervisor
from meat_mcp.daemon.sample_pipeline import (
    EventDispatcher,
    NullDispatcher,
    SampleEnvelope,
    SamplePipeline,
)
from meat_mcp.daemon.scanner import (
    CombustionScanner,
    ProbeDiscovery,
)
from meat_mcp.storage import (
    Probe,
    Repository,
    Sample,
    now_ms,
)

_LOG = logging.getLogger(__name__)


class DaemonError(Exception):
    """Base class for structured errors the RPC layer maps to error codes."""


class ProbeDisconnectedError(DaemonError):
    """Operation requires a GATT connection but the probe is not connected."""


class WriteDisabledError(DaemonError):
    """Operation requires ``allow_writes`` and config has it disabled."""


class ProbeUnknownError(DaemonError):
    """No probe with the given serial has been discovered."""


# Names of fields the daemon can hot-reload via SIGHUP.
HOT_RELOADABLE_FIELDS: frozenset[str] = frozenset(
    {
        "allow_writes",
        "milestones_minutes",
        "log_verbosity",
        "ntfy_enabled",
        "webhook_enabled",
        "macos_enabled",
        "not_inserted_close_seconds",
    }
)

# Restart-only fields. SIGHUP logs-and-ignores these.
RESTART_ONLY_FIELDS: frozenset[str] = frozenset(
    {
        "storage_path",
        "retention_days",
        "socket_path",
        "ntfy_topic",
        "webhook_url",
    }
)


@dataclass
class DaemonConfig:
    """Daemon runtime configuration.

    Hot-reloadable subset is documented in :data:`HOT_RELOADABLE_FIELDS`.
    Restart-only fields cannot change at runtime — :meth:`Daemon.apply_reload`
    logs and ignores any changes to them.
    """

    storage_path: Path = field(default_factory=lambda: Path("./meat.db"))
    retention_days: int = 30
    socket_path: Path = field(default_factory=lambda: Path("./meat-mcp.sock"))
    allow_writes: bool = True
    milestones_minutes: tuple[int, ...] = (60, 30, 10)
    log_verbosity: str = "INFO"
    ntfy_enabled: bool = True
    webhook_enabled: bool = False
    macos_enabled: bool = True
    ntfy_topic: str | None = None
    webhook_url: str | None = None
    not_inserted_close_seconds: int = 300


@dataclass
class ProbeSnapshot:
    """In-memory snapshot of a probe's most recent state."""

    serial: str
    status: ProbeStatus | None = None
    last_status_ts_ms: int | None = None
    rssi: int | None = None
    session_id: int | None = None
    cook_id: int | None = None
    connection_state: str = "discovered"


@dataclass
class Daemon:
    """The long-running daemon.

    Construct with a :class:`Repository` and a :class:`DaemonConfig`. Optional:
    ``dispatcher`` (defaults to :class:`NullDispatcher`); ``scanner_factory``
    and ``supervisor_factory`` for testability.
    """

    repository: Repository
    config: DaemonConfig
    dispatcher: EventDispatcher = field(default_factory=NullDispatcher)
    scanner_factory: Callable[..., Any] | None = None
    supervisor_factory: Callable[..., ProbeSupervisor] | None = None
    now_ms_fn: Callable[[], int] = field(default=now_ms)

    # Internals
    _scanner: CombustionScanner | None = field(default=None, init=False)
    _pipeline: SamplePipeline | None = field(default=None, init=False)
    _segmenter: CookSegmenter | None = field(default=None, init=False)
    _supervisors: dict[str, ProbeSupervisor] = field(default_factory=dict, init=False)
    snapshots: dict[str, ProbeSnapshot] = field(default_factory=dict, init=False)
    _stop_event: asyncio.Event = field(init=False)
    _started_at_ms: int | None = field(default=None, init=False)
    _ignored_reload_fields: list[str] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self._stop_event = asyncio.Event()

    # --- public API used by U6/U9 ----------------------------------------

    async def list_probes(self) -> list[ProbeSnapshot]:
        return list(self.snapshots.values())

    async def get_status(self, probe_serial: str) -> ProbeSnapshot:
        snap = self.snapshots.get(probe_serial)
        if snap is None:
            raise ProbeUnknownError(probe_serial)
        return snap

    async def set_target(self, probe_serial: str, temp_c: float) -> None:
        """Issue a Set Prediction (target temperature) write."""
        if not self.config.allow_writes:
            await self._audit_write(probe_serial, "set_target", "denied_writes_disabled", temp_c)
            raise WriteDisabledError("allow_writes is disabled in config")

        sup = self._supervisors.get(probe_serial)
        if sup is None:
            raise ProbeUnknownError(probe_serial)
        if not sup.is_connected:
            await self._audit_write(probe_serial, "set_target", "denied_disconnected", temp_c)
            raise ProbeDisconnectedError(probe_serial)

        # encode_set_prediction raises OutOfRangeError if temp_c is outside
        # bounds — let it propagate so U6 maps to "out_of_range".
        frame = encode_set_prediction(temp_c, PredictionMode.TIME_TO_REMOVAL)
        try:
            await sup.write_uart(frame)
        except Exception:
            await self._audit_write(probe_serial, "set_target", "error", temp_c)
            raise
        await self._audit_write(probe_serial, "set_target", "ok", temp_c)
        if self._segmenter is not None:
            await self._segmenter.on_set_prediction(probe_serial)

    async def set_alarms(
        self,
        probe_serial: str,
        alarms: tuple[SensorAlarm, ...] | None = None,
    ) -> None:
        """Issue a Set Probe High/Low Alarms write.

        v0.1 accepts a complete 11-sensor alarm tuple. Convenience wrappers
        belong in U6 (the MCP tool surface).
        """
        if not self.config.allow_writes:
            await self._audit_write(probe_serial, "set_alarms", "denied_writes_disabled", None)
            raise WriteDisabledError("allow_writes is disabled in config")

        sup = self._supervisors.get(probe_serial)
        if sup is None:
            raise ProbeUnknownError(probe_serial)
        if not sup.is_connected:
            await self._audit_write(probe_serial, "set_alarms", "denied_disconnected", None)
            raise ProbeDisconnectedError(probe_serial)

        if alarms is None:
            alarms = empty_sensor_alarms()
        frame = encode_set_alarms(alarms)
        try:
            await sup.write_uart(frame)
        except Exception:
            await self._audit_write(probe_serial, "set_alarms", "error", None)
            raise
        await self._audit_write(probe_serial, "set_alarms", "ok", None)

    async def reset_cook(self, probe_serial: str) -> None:
        """Manual cook-reset. Always allowed — no ``allow_writes`` gate."""
        if self._segmenter is None:
            raise DaemonError("daemon not started")
        decision = await self._segmenter.request_reset(probe_serial)
        ts = self.now_ms_fn()
        # Audit event is the primary record; we synthesize a sample-less
        # commit by writing the events directly.
        if decision.events:
            for event in decision.events:
                await self.repository.record_sample_with_events(
                    Sample(
                        probe_serial=probe_serial,
                        session_id=0,
                        sequence_number=-1,  # synthetic — won't conflict
                        sample_at_ms=ts,
                        cook_id=event.cook_id,
                    ),
                    events=(event,),
                )
        snap = self.snapshots.get(probe_serial)
        if snap is not None:
            snap.cook_id = decision.cook_id

    async def diagnose_stats(self) -> dict[str, Any]:
        repo_stats = await self.repository.diagnose_stats()
        pipeline_stats = self._pipeline.stats() if self._pipeline is not None else {}
        return {
            "uptime_ms": (self.now_ms_fn() - self._started_at_ms)
            if self._started_at_ms is not None
            else 0,
            "probes": len(self._supervisors),
            **repo_stats,
            **pipeline_stats,
            "ignored_reload_fields": list(self._ignored_reload_fields),
        }

    def apply_reload(self, new_config: DaemonConfig) -> list[str]:
        """Apply the hot-reloadable subset of the new config.

        Returns the names of fields that were ignored because they're
        restart-only. The caller (signal handler / RPC) logs them.
        """
        ignored: list[str] = []
        old = self.config
        for field_name in RESTART_ONLY_FIELDS:
            if getattr(new_config, field_name) != getattr(old, field_name):
                ignored.append(field_name)

        # Apply hot-reloadable subset.
        old.allow_writes = new_config.allow_writes
        old.log_verbosity = new_config.log_verbosity
        old.ntfy_enabled = new_config.ntfy_enabled
        old.webhook_enabled = new_config.webhook_enabled
        old.macos_enabled = new_config.macos_enabled
        old.milestones_minutes = tuple(new_config.milestones_minutes)
        old.not_inserted_close_seconds = new_config.not_inserted_close_seconds

        if self._segmenter is not None:
            self._segmenter.update_milestones(old.milestones_minutes)
            self._segmenter.update_close_seconds(old.not_inserted_close_seconds)

        self._ignored_reload_fields = ignored
        if ignored:
            _LOG.info("SIGHUP reload ignored restart-only fields: %s", ignored)
        return ignored

    # --- start / stop ----------------------------------------------------

    async def start(self) -> None:
        if self._started_at_ms is not None:
            return
        self._segmenter = CookSegmenter(
            open_cook=self._open_cook,
            close_cook=self._close_cook,
            now_ms_fn=self.now_ms_fn,
            milestones_minutes=tuple(self.config.milestones_minutes),
            not_inserted_close_seconds=self.config.not_inserted_close_seconds,
        )
        self._pipeline = SamplePipeline(
            repository=self.repository,
            dispatcher=self.dispatcher,
            post_commit=self._post_commit,
        )
        await self._pipeline.start()

        if self.scanner_factory is not None:
            self._scanner = self.scanner_factory(on_discovery=self._on_discovery)
        else:
            self._scanner = CombustionScanner(on_discovery=self._on_discovery)
        await self._scanner.start()

        self._started_at_ms = self.now_ms_fn()

    async def stop(self) -> None:
        self._stop_event.set()
        if self._scanner is not None:
            try:
                await self._scanner.stop()
            except Exception:
                _LOG.exception("error stopping scanner")
            self._scanner = None

        # Stop supervisors in parallel.
        if self._supervisors:
            stops = [sup.stop() for sup in self._supervisors.values()]
            await asyncio.gather(*stops, return_exceptions=True)
            self._supervisors.clear()

        if self._pipeline is not None:
            await self._pipeline.stop(drain=True)
            self._pipeline = None

    async def run(self) -> None:
        """Run forever until SIGTERM/SIGINT.

        Installs the asyncio signal handlers per Lynn Root's pattern. This
        is the entry point ``meat-mcp daemon`` (U7) calls.
        """
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):  # pragma: no cover - Windows
                loop.add_signal_handler(
                    sig, lambda s=sig: asyncio.create_task(self._handle_signal(s))
                )
        with contextlib.suppress(NotImplementedError, AttributeError):  # pragma: no cover
            loop.add_signal_handler(signal.SIGHUP, self._handle_sighup)

        await self.start()
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()

    async def _handle_signal(self, sig: signal.Signals) -> None:
        _LOG.info("received %s; shutting down", sig.name)
        self._stop_event.set()

    def _handle_sighup(self) -> None:
        # Hot-reload would normally re-read the config file; for v0.1 we
        # simply re-apply the current config so the segmenter picks up any
        # programmatic changes. U7 wires the file-reload step.
        _LOG.info("SIGHUP received; reapplying hot-reloadable config")
        self.apply_reload(self.config)

    # --- internal callbacks ----------------------------------------------

    async def _open_cook(self, probe_serial: str, ts_ms: int) -> int:
        return await self.repository.open_cook(probe_serial, started_at_ms=ts_ms)

    async def _close_cook(self, cook_id: int, ts_ms: int) -> None:
        await self.repository.close_cook(cook_id, ended_at_ms=ts_ms)

    async def _on_discovery(self, discovery: ProbeDiscovery) -> None:
        serial = discovery.advertisement.serial
        ts = self.now_ms_fn()

        # Snapshot bookkeeping.
        snap = self.snapshots.get(serial)
        if snap is None:
            snap = ProbeSnapshot(serial=serial)
            self.snapshots[serial] = snap
        snap.rssi = discovery.rssi
        snap.connection_state = "discovered"

        # Persist probe row (idempotent upsert).
        await self.repository.upsert_probe(
            Probe(
                serial=serial,
                color=str(int(discovery.advertisement.color)),
                first_seen_ms=ts,
                last_seen_ms=ts,
            )
        )

        # Spawn a supervisor on first discovery; refresh the device on rediscovery.
        sup = self._supervisors.get(serial)
        if sup is None:
            if self.supervisor_factory is not None:
                sup = self.supervisor_factory(
                    probe_serial=serial,
                    device=discovery.device,
                    on_status=self._on_status,
                    now_ms_fn=self.now_ms_fn,
                )
            else:
                sup = ProbeSupervisor(
                    probe_serial=serial,
                    device=discovery.device,
                    on_status=self._on_status,
                    now_ms_fn=self.now_ms_fn,
                )
            self._supervisors[serial] = sup
            await sup.start()
        else:
            sup.update_device(discovery.device)
            # Reconnect-from-advertisement heuristics (cheap to compute here).
            self._maybe_request_reconnect(sup, discovery)

    def _maybe_request_reconnect(self, sup: ProbeSupervisor, discovery: ProbeDiscovery) -> None:
        if sup.is_connected:
            return
        if sup.state.connection_state != "advertisement_only":
            return
        ad = discovery.advertisement
        t1 = ad.temperatures.values[0]
        # Determine virtual core / ambient from indices.
        vc_idx = ad.virtual_sensors.virtual_core_index
        va_idx = ad.virtual_sensors.virtual_ambient_index
        try:
            virtual_core = ad.temperatures.values[vc_idx]
        except IndexError:  # pragma: no cover - defensive
            virtual_core = t1
        try:
            virtual_ambient = ad.temperatures.values[va_idx]
        except IndexError:  # pragma: no cover - defensive
            virtual_ambient = ad.temperatures.values[-1]

        if t1 > 35.0:
            sup.request_reconnect()
            return
        if virtual_ambient > 40.0 and virtual_ambient > virtual_core:
            sup.request_reconnect()

    async def _on_status(
        self,
        probe_serial: str,
        status: ProbeStatus,
        session_id: int,
        ts_ms: int,
    ) -> None:
        """Status callback invoked by a supervisor on every parsed notification.

        Runs the cook segmenter, then enqueues a SampleEnvelope onto the
        sample pipeline. Snapshot is updated post-commit (in :meth:`_post_commit`).
        """
        assert self._segmenter is not None
        assert self._pipeline is not None

        decision = await self._segmenter.on_sample(probe_serial, status, session_id, ts_ms)

        sample = self._build_sample(
            probe_serial=probe_serial,
            status=status,
            session_id=session_id,
            ts_ms=ts_ms,
            cook_id=decision.cook_id,
        )
        envelope = SampleEnvelope(
            sample=sample,
            events=decision.events,
            dedup_keys=decision.dedup_keys,
        )
        self._pipeline.enqueue(envelope)

        # Update snapshot eagerly so reads don't lag behind the commit.
        snap = self.snapshots.setdefault(probe_serial, ProbeSnapshot(serial=probe_serial))
        snap.status = status
        snap.last_status_ts_ms = ts_ms
        snap.session_id = session_id
        snap.cook_id = decision.cook_id
        snap.connection_state = "connected"

    async def _post_commit(self, envelope: SampleEnvelope) -> None:
        """Mark events as notified after the dispatcher has had its turn.

        The pipeline calls this between the SQLite commit and the dispatcher
        loop. We let the pipeline drive dispatch — here we only update the
        snapshot's persisted-cook-id pointer (already done synchronously in
        ``_on_status``, so this is a no-op for v0.1).
        """
        return None

    async def _audit_write(
        self,
        probe_serial: str,
        op: str,
        outcome: str,
        value: float | None,
    ) -> None:
        """Write a ``write_attempt`` audit event row.

        Audit rows are persisted via the same multi-event commit path so an
        inflight crash leaves the audit consistent. For v0.1 we use a
        minimal sample row carrying the audit event; in U6 the request_id
        will get plumbed through here.
        """
        from meat_mcp.storage import Event

        event = Event(
            probe_serial=probe_serial,
            cook_id=None,
            kind="write_attempt",
            value=value,
            occurred_at_ms=self.now_ms_fn(),
        )
        # Fire-and-forget the audit row; failures should not mask the
        # original write outcome.
        try:
            sample = Sample(
                probe_serial=probe_serial,
                session_id=0,
                sequence_number=-2,  # synthetic; PK is (serial, session, seq)
                sample_at_ms=self.now_ms_fn(),
                cook_id=None,
            )
            # Use a unique seq per audit row to avoid INSERT OR IGNORE
            # silently dropping the second audit. Use a negative monotonic
            # counter to keep them out of real-sample space.
            sample = self._next_audit_sample(sample, op, outcome)
            await self.repository.record_sample_with_events(sample, events=(event,))
        except Exception:
            _LOG.exception("failed to write audit row for %s/%s", probe_serial, op)

    _audit_seq_counter: int = field(default=-100, init=False)

    def _next_audit_sample(self, sample: Sample, op: str, outcome: str) -> Sample:
        # Mutate the sample to use the next audit sequence number. Audit rows
        # share a synthetic session_id=0 namespace; we step the seq counter.
        self._audit_seq_counter -= 1
        return Sample(
            probe_serial=sample.probe_serial,
            session_id=0,
            sequence_number=self._audit_seq_counter,
            sample_at_ms=sample.sample_at_ms,
            cook_id=sample.cook_id,
            raw_blob=f"{op}:{outcome}".encode(),
        )

    def _build_sample(
        self,
        *,
        probe_serial: str,
        status: ProbeStatus,
        session_id: int,
        ts_ms: int,
        cook_id: int | None,
    ) -> Sample:
        """Project a parsed ProbeStatus into the Sample dataclass for storage."""
        # Virtual-sensor projection: pick the indexed thermistor value.
        vc_idx = status.virtual_sensors.virtual_core_index
        vs_idx = status.virtual_sensors.virtual_surface_index
        va_idx = status.virtual_sensors.virtual_ambient_index
        temps = status.temperatures.values
        virtual_core = temps[vc_idx] if 0 <= vc_idx < len(temps) else None
        virtual_surface = temps[vs_idx] if 0 <= vs_idx < len(temps) else None
        virtual_ambient = temps[va_idx] if 0 <= va_idx < len(temps) else None

        # Instant Read mode masks T2..T8; check ProbeMode rather than just T1.
        if status.mode == status.mode.__class__.INSTANT_READ:
            raw_temps = (temps[0], None, None, None, None, None, None, None)
        else:
            raw_temps = temps

        battery_low = (
            status.battery == status.battery.__class__.LOW
            if hasattr(status.battery, "__class__")
            else False
        )

        return Sample(
            probe_serial=probe_serial,
            session_id=session_id,
            sequence_number=status.max_sequence_number,
            sample_at_ms=ts_ms,
            cook_id=cook_id,
            virtual_core_c=virtual_core,
            virtual_surface_c=virtual_surface,
            virtual_ambient_c=virtual_ambient,
            raw_temps_c=tuple(raw_temps),
            prediction_state=int(status.prediction.state),
            prediction_mode=int(status.prediction.mode),
            prediction_type=int(status.prediction.type),
            set_point_c=status.prediction.set_point_c,
            eta_seconds=status.prediction.eta_seconds,
            estimated_core_c=status.prediction.estimated_core_c,
            battery_low=battery_low,
        )


__all__ = [
    "HOT_RELOADABLE_FIELDS",
    "RESTART_ONLY_FIELDS",
    "Daemon",
    "DaemonConfig",
    "DaemonError",
    "ProbeDisconnectedError",
    "ProbeSnapshot",
    "ProbeUnknownError",
    "WriteDisabledError",
]


# mypy convenience for the unused PredictionState import (it's part of the
# public surface re-export elsewhere). Tag as used here.
_ = PredictionState
