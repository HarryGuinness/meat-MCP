"""Async repository over the meat-mcp SQLite database.

Single-writer model: the daemon owns the only write connection. Reads can run
through additional connections in WAL mode (the v0.2 troubleshoot phase will
exercise this; v0.1 only writes).

Multi-event commit boundary
---------------------------

The plan's central correctness rule is that a single sample may produce
multiple derived rows (an alarm event + a milestone event + dedup keys).
:meth:`Repository.record_sample_with_events` writes every row in one
``BEGIN IMMEDIATE`` transaction *with the sample as INSERT OR IGNORE and the
events/dedup rows as unconditional INSERTs decoupled from sample-row
existence*.

That decoupling matters: a parser bug or future constraint that rejects the
sample row must not roll back the event rows we computed from it. Otherwise
alarms vanish silently and the user has no signal anything went wrong.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite

from meat_mcp.storage.schema import (
    SCHEMA_VERSION,
    ConfigError,
    StorageError,
    apply_pragmas,
    get_user_version,
    migrate,
)

# --- typed records ---------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    serial: str
    color: str | None
    first_seen_ms: int
    last_seen_ms: int
    friendly_name: str | None = None


@dataclass(frozen=True)
class Cook:
    id: int | None
    probe_serial: str
    started_at_ms: int
    ended_at_ms: int | None = None
    target_c: float | None = None
    notes: str | None = None


@dataclass(frozen=True)
class Sample:
    probe_serial: str
    session_id: int
    sequence_number: int
    sample_at_ms: int
    cook_id: int | None = None
    virtual_core_c: float | None = None
    virtual_surface_c: float | None = None
    virtual_ambient_c: float | None = None
    raw_temps_c: tuple[float | None, ...] = ()
    prediction_state: int | None = None
    prediction_mode: int | None = None
    prediction_type: int | None = None
    set_point_c: float | None = None
    eta_seconds: int | None = None
    estimated_core_c: float | None = None
    battery_low: bool = False
    rssi: int | None = None
    raw_blob: bytes | None = None


@dataclass(frozen=True)
class Event:
    probe_serial: str
    cook_id: int | None
    kind: str
    value: float | None
    occurred_at_ms: int
    id: int | None = None
    notified: bool = False


@dataclass(frozen=True)
class DedupKey:
    cook_id: int
    event_kind: str
    threshold: float


# --- repository ------------------------------------------------------------


def now_ms() -> int:
    return int(time.time() * 1000)


def _expand_raw_temps(raw_temps_c: Sequence[float | None]) -> tuple[float | None, ...]:
    if len(raw_temps_c) > 8:
        raise ConfigError(f"raw_temps_c must have at most 8 entries, got {len(raw_temps_c)}")
    padded: list[float | None] = list(raw_temps_c) + [None] * (8 - len(raw_temps_c))
    return tuple(padded)


@dataclass
class Repository:
    """Async wrapper around the daemon's SQLite database.

    Use :meth:`open` (classmethod) to construct one — it runs migrations,
    refuses to start on a too-new schema, and applies PRAGMAs.
    """

    path: Path
    _conn: aiosqlite.Connection
    _write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @classmethod
    async def open(cls, path: Path | str, *, max_known: int = SCHEMA_VERSION) -> Repository:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = await aiosqlite.connect(path)
        except aiosqlite.OperationalError as exc:  # pragma: no cover - defensive
            raise StorageError(f"failed to open SQLite database at {path}: {exc}") from exc

        try:
            await apply_pragmas(conn)
            await migrate(conn, max_known=max_known)
        except Exception:
            await conn.close()
            raise

        return cls(path=path, _conn=conn)

    async def close(self) -> None:
        await self._conn.close()

    @asynccontextmanager
    async def _txn(self) -> Any:
        async with self._write_lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                await self._conn.rollback()
                raise
            else:
                await self._conn.commit()

    # --- probes -----------------------------------------------------------

    async def upsert_probe(self, probe: Probe) -> None:
        async with self._txn() as conn:
            await conn.execute(
                """
                INSERT INTO probes (serial, color, first_seen_ms, last_seen_ms, friendly_name)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(serial) DO UPDATE SET
                    color         = COALESCE(excluded.color, probes.color),
                    last_seen_ms  = MAX(probes.last_seen_ms, excluded.last_seen_ms),
                    friendly_name = COALESCE(excluded.friendly_name, probes.friendly_name)
                """,
                (
                    probe.serial,
                    probe.color,
                    probe.first_seen_ms,
                    probe.last_seen_ms,
                    probe.friendly_name,
                ),
            )

    async def get_probe(self, serial: str) -> Probe | None:
        async with self._conn.execute(
            "SELECT serial, color, first_seen_ms, last_seen_ms, friendly_name "
            "FROM probes WHERE serial = ?",
            (serial,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return Probe(
            serial=row[0],
            color=row[1],
            first_seen_ms=row[2],
            last_seen_ms=row[3],
            friendly_name=row[4],
        )

    # --- cooks ------------------------------------------------------------

    async def open_cook(
        self,
        probe_serial: str,
        *,
        started_at_ms: int | None = None,
        target_c: float | None = None,
    ) -> int:
        ts = started_at_ms if started_at_ms is not None else now_ms()
        async with self._txn() as conn:
            cursor = await conn.execute(
                "INSERT INTO cooks (probe_serial, started_at_ms, target_c) VALUES (?, ?, ?)",
                (probe_serial, ts, target_c),
            )
            cook_id = cursor.lastrowid
            await cursor.close()
        assert cook_id is not None
        return int(cook_id)

    async def close_cook(self, cook_id: int, *, ended_at_ms: int | None = None) -> None:
        ts = ended_at_ms if ended_at_ms is not None else now_ms()
        async with self._txn() as conn:
            await conn.execute(
                "UPDATE cooks SET ended_at_ms = ? WHERE id = ? AND ended_at_ms IS NULL",
                (ts, cook_id),
            )

    async def get_open_cook(self, probe_serial: str) -> Cook | None:
        async with self._conn.execute(
            "SELECT id, probe_serial, started_at_ms, ended_at_ms, target_c, notes "
            "FROM cooks WHERE probe_serial = ? AND ended_at_ms IS NULL "
            "ORDER BY started_at_ms DESC LIMIT 1",
            (probe_serial,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return Cook(
            id=row[0],
            probe_serial=row[1],
            started_at_ms=row[2],
            ended_at_ms=row[3],
            target_c=row[4],
            notes=row[5],
        )

    # --- samples + events (the load-bearing commit boundary) -------------

    async def record_sample_with_events(
        self,
        sample: Sample,
        events: Iterable[Event] = (),
        dedup_keys: Iterable[DedupKey] = (),
    ) -> None:
        """Atomically write a sample row, derived events, and dedup keys.

        - The sample row uses ``INSERT OR IGNORE`` so a duplicated
          ``(probe_serial, session_id, sequence_number)`` from BLE notification
          replay is a silent no-op rather than a constraint failure that
          aborts the bundled events.
        - Event rows are unconditional ``INSERT``s with no FK to samples — a
          parser bug or future sample-side constraint that prevents the sample
          from landing must NOT silently swallow the alarms we computed from
          that sample.
        - Dedup rows are unconditional ``INSERT OR IGNORE``s so a re-fire on
          the same ``(cook_id, event_kind, threshold)`` is idempotent.

        Notification dispatch is the caller's responsibility and happens
        after this returns; on dispatch success, :meth:`mark_event_notified`
        runs in its own transaction.
        """
        events_list = list(events)
        dedup_list = list(dedup_keys)
        raw_temps = _expand_raw_temps(sample.raw_temps_c)

        async with self._txn() as conn:
            await conn.execute(
                """
                INSERT OR IGNORE INTO samples (
                    probe_serial, session_id, sequence_number, sample_at_ms, cook_id,
                    virtual_core_c, virtual_surface_c, virtual_ambient_c,
                    t1_c, t2_c, t3_c, t4_c, t5_c, t6_c, t7_c, t8_c,
                    prediction_state, prediction_mode, prediction_type,
                    set_point_c, eta_seconds, estimated_core_c,
                    battery_low, rssi, raw_blob
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sample.probe_serial,
                    sample.session_id,
                    sample.sequence_number,
                    sample.sample_at_ms,
                    sample.cook_id,
                    sample.virtual_core_c,
                    sample.virtual_surface_c,
                    sample.virtual_ambient_c,
                    *raw_temps,
                    sample.prediction_state,
                    sample.prediction_mode,
                    sample.prediction_type,
                    sample.set_point_c,
                    sample.eta_seconds,
                    sample.estimated_core_c,
                    1 if sample.battery_low else 0,
                    sample.rssi,
                    sample.raw_blob,
                ),
            )

            for event in events_list:
                await conn.execute(
                    """
                    INSERT INTO events (
                        probe_serial, cook_id, kind, value, occurred_at_ms, notified
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.probe_serial,
                        event.cook_id,
                        event.kind,
                        event.value,
                        event.occurred_at_ms,
                        1 if event.notified else 0,
                    ),
                )

            for key in dedup_list:
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO notification_dedup
                        (cook_id, event_kind, threshold, dispatched_at_ms)
                    VALUES (?, ?, ?, ?)
                    """,
                    (key.cook_id, key.event_kind, key.threshold, now_ms()),
                )

    async def try_register_dedup(self, cook_id: int, event_kind: str, threshold: float) -> bool:
        """Atomically claim a dedup slot. Returns True if newly inserted.

        Returns False (without inserting) if the slot already exists. Used by
        the dispatcher to gate "should I fire this notification?".
        """
        async with self._txn() as conn:
            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO notification_dedup
                    (cook_id, event_kind, threshold, dispatched_at_ms)
                VALUES (?, ?, ?, ?)
                """,
                (cook_id, event_kind, threshold, now_ms()),
            )
            inserted = cursor.rowcount > 0
            await cursor.close()
        return inserted

    async def mark_event_notified(self, event_id: int) -> None:
        async with self._txn() as conn:
            await conn.execute("UPDATE events SET notified = 1 WHERE id = ?", (event_id,))

    async def get_sample(
        self, probe_serial: str, session_id: int, sequence_number: int
    ) -> Sample | None:
        async with self._conn.execute(
            """
            SELECT probe_serial, session_id, sequence_number, sample_at_ms, cook_id,
                   virtual_core_c, virtual_surface_c, virtual_ambient_c,
                   t1_c, t2_c, t3_c, t4_c, t5_c, t6_c, t7_c, t8_c,
                   prediction_state, prediction_mode, prediction_type,
                   set_point_c, eta_seconds, estimated_core_c,
                   battery_low, rssi, raw_blob
            FROM samples
            WHERE probe_serial = ? AND session_id = ? AND sequence_number = ?
            """,
            (probe_serial, session_id, sequence_number),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return Sample(
            probe_serial=row[0],
            session_id=row[1],
            sequence_number=row[2],
            sample_at_ms=row[3],
            cook_id=row[4],
            virtual_core_c=row[5],
            virtual_surface_c=row[6],
            virtual_ambient_c=row[7],
            raw_temps_c=tuple(row[8:16]),
            prediction_state=row[16],
            prediction_mode=row[17],
            prediction_type=row[18],
            set_point_c=row[19],
            eta_seconds=row[20],
            estimated_core_c=row[21],
            battery_low=bool(row[22]),
            rssi=row[23],
            raw_blob=row[24],
        )

    async def count_samples(self) -> int:
        async with self._conn.execute("SELECT COUNT(*) FROM samples") as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    # --- retention --------------------------------------------------------

    async def prune_older_than(
        self,
        retention_days: int,
        *,
        batch_size: int = 5_000,
        now_ms_override: int | None = None,
    ) -> int:
        """Delete samples and events older than ``retention_days``.

        Runs in bounded batches with one transaction per batch and an
        ``asyncio.sleep(0)`` yield between batches so the sample writer never
        starves. Returns the total number of rows deleted across both tables.
        """
        if retention_days <= 0:
            raise ConfigError(f"retention_days must be positive, got {retention_days}")
        if batch_size <= 0:
            raise ConfigError(f"batch_size must be positive, got {batch_size}")

        cutoff_ms = (now_ms_override if now_ms_override is not None else now_ms()) - (
            retention_days * 86_400_000
        )
        deleted = 0

        for table, ts_col in (("samples", "sample_at_ms"), ("events", "occurred_at_ms")):
            while True:
                async with self._txn() as conn:
                    cursor = await conn.execute(
                        f"DELETE FROM {table} WHERE rowid IN ("
                        f"  SELECT rowid FROM {table} WHERE {ts_col} < ? LIMIT ?)",
                        (cutoff_ms, batch_size),
                    )
                    n = cursor.rowcount
                    await cursor.close()
                deleted += max(n, 0)
                if n < batch_size:
                    break
                await asyncio.sleep(0)

        return deleted

    # --- diagnostics ------------------------------------------------------

    async def schema_version(self) -> int:
        return await get_user_version(self._conn)

    async def diagnose_stats(self) -> dict[str, int]:
        async with self._conn.execute(
            "SELECT "
            "(SELECT COUNT(*) FROM probes), "
            "(SELECT COUNT(*) FROM samples), "
            "(SELECT COUNT(*) FROM events), "
            "(SELECT COUNT(*) FROM cooks WHERE ended_at_ms IS NULL)"
        ) as cursor:
            row = await cursor.fetchone()
        assert row is not None
        return {
            "probes": int(row[0]),
            "samples": int(row[1]),
            "events": int(row[2]),
            "open_cooks": int(row[3]),
        }
