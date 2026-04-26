"""Schema definition, migration framework, and PRAGMAs.

The migration framework is shipped in v0.1 even though only v1 exists, with a
synthetic v0 -> v1 step exercised in tests. This is to verify the framework
itself works before any v2 migration runs against real users' databases.

The 0.1.x line never bumps ``SCHEMA_VERSION`` (see plan: Scope Boundaries
"No schema changes within the 0.1.x line"). Bug fixes that require schema
changes block on the next minor.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import aiosqlite

# The latest schema version this build understands. Bumping this is a 0.2+
# concern only; CI enforces byte-equality of the v1 schema dump across 0.1.x.
SCHEMA_VERSION = 1


class StorageError(Exception):
    """Base class for storage-layer failures the daemon needs to distinguish."""


class SchemaTooNewError(StorageError):
    """Raised when the on-disk schema is newer than this build understands.

    This typically means the user pipx-downgraded the package across a minor
    boundary. The daemon refuses to start; the DB file is left untouched so a
    re-upgrade can resume cleanly.
    """

    def __init__(self, on_disk: int, max_known: int) -> None:
        self.on_disk = on_disk
        self.max_known = max_known
        super().__init__(
            f"on-disk schema version {on_disk} is newer than this build supports "
            f"(max known: {max_known}); reinstall a newer meat-mcp or remove the database"
        )


class ConfigError(StorageError):
    """Raised for configuration values the storage layer can't honor."""


# --- v1 schema ---------------------------------------------------------------

V1_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS probes (
        serial         TEXT PRIMARY KEY,
        color          TEXT,
        first_seen_ms  INTEGER NOT NULL,
        last_seen_ms   INTEGER NOT NULL,
        friendly_name  TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cooks (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        probe_serial   TEXT NOT NULL,
        started_at_ms  INTEGER NOT NULL,
        ended_at_ms    INTEGER,
        target_c       REAL,
        notes          TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cooks_probe_open
        ON cooks (probe_serial, ended_at_ms)
    """,
    # Samples: PK is (probe_serial, session_id, sequence_number). session_id
    # is required because probes reset their sequence counters across battery
    # swaps; without it, INSERT OR IGNORE would silently overwrite prior-session
    # data and INSERT would fail loudly.
    """
    CREATE TABLE IF NOT EXISTS samples (
        probe_serial         TEXT    NOT NULL,
        session_id           INTEGER NOT NULL,
        sequence_number      INTEGER NOT NULL,
        sample_at_ms         INTEGER NOT NULL,
        cook_id              INTEGER,
        virtual_core_c       REAL,
        virtual_surface_c    REAL,
        virtual_ambient_c    REAL,
        t1_c                 REAL,
        t2_c                 REAL,
        t3_c                 REAL,
        t4_c                 REAL,
        t5_c                 REAL,
        t6_c                 REAL,
        t7_c                 REAL,
        t8_c                 REAL,
        prediction_state     INTEGER,
        prediction_mode      INTEGER,
        prediction_type      INTEGER,
        set_point_c          REAL,
        eta_seconds          INTEGER,
        estimated_core_c     REAL,
        battery_low          INTEGER NOT NULL DEFAULT 0,
        rssi                 INTEGER,
        raw_blob             BLOB,
        PRIMARY KEY (probe_serial, session_id, sequence_number)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_samples_at
        ON samples (sample_at_ms)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_samples_cook
        ON samples (cook_id, sample_at_ms)
    """,
    # Events do NOT carry an FK to samples — they must commit even if the
    # bundled sample row hits a constraint and rolls back. The plan calls this
    # out explicitly; without it, a parser bug could silently swallow alarms.
    """
    CREATE TABLE IF NOT EXISTS events (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        probe_serial   TEXT NOT NULL,
        cook_id        INTEGER,
        kind           TEXT NOT NULL,
        value          REAL,
        occurred_at_ms INTEGER NOT NULL,
        notified       INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_events_unnotified
        ON events (notified, occurred_at_ms)
    """,
    """
    CREATE TABLE IF NOT EXISTS notification_dedup (
        cook_id         INTEGER NOT NULL,
        event_kind      TEXT    NOT NULL,
        threshold       REAL    NOT NULL,
        dispatched_at_ms INTEGER NOT NULL,
        PRIMARY KEY (cook_id, event_kind, threshold)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT
    )
    """,
)


# --- migration framework ----------------------------------------------------

MigrationStep = Callable[[aiosqlite.Connection], Awaitable[None]]


@dataclass(frozen=True)
class Migration:
    """One step in the schema migration ladder.

    Steps are applied in order under one transaction each. ``user_version`` is
    bumped as the last statement of the same transaction, so a crash mid-step
    leaves the DB at the prior version (consistent and re-runnable).
    """

    from_version: int
    to_version: int
    apply: MigrationStep


async def _apply_v0_to_v1(conn: aiosqlite.Connection) -> None:
    """Apply the v1 DDL.

    This is the only real migration in v0.1. The synthetic ``test_migrations``
    suite exercises the framework end-to-end so v1->v2 isn't first-tested in
    production; that test fakes a "v0" DB (one with ``user_version=0`` and no
    application tables) and asserts this step lands cleanly.
    """
    for stmt in V1_DDL:
        await conn.execute(stmt)


# Migrations are forward-only and ordered. New entries append; existing
# entries are never edited — the on-disk DBs that already ran them won't run
# them again.
MIGRATIONS: tuple[Migration, ...] = (
    Migration(from_version=0, to_version=1, apply=_apply_v0_to_v1),
)


async def get_user_version(conn: aiosqlite.Connection) -> int:
    cursor = await conn.execute("PRAGMA user_version")
    row = await cursor.fetchone()
    await cursor.close()
    return int(row[0]) if row else 0


async def set_user_version(conn: aiosqlite.Connection, version: int) -> None:
    # PRAGMA user_version doesn't accept parameter substitution; the integer
    # is interpolated directly. We control the value (it's our own constant).
    await conn.execute(f"PRAGMA user_version = {int(version)}")


async def apply_pragmas(conn: aiosqlite.Connection) -> None:
    """Apply the per-connection PRAGMAs documented in the plan.

    ``journal_mode=WAL`` is persistent (set once at init); the rest are
    per-connection and must be set on every acquired connection.
    """
    await conn.execute("PRAGMA journal_mode = WAL")
    await conn.execute("PRAGMA synchronous = NORMAL")
    await conn.execute("PRAGMA foreign_keys = ON")
    await conn.execute("PRAGMA busy_timeout = 5000")
    await conn.execute("PRAGMA temp_store = MEMORY")


async def migrate(conn: aiosqlite.Connection, *, max_known: int = SCHEMA_VERSION) -> int:
    """Run every applicable migration in order, return the resulting version.

    Refuses to operate (raises :class:`SchemaTooNewError`) if the on-disk
    version is greater than ``max_known``. The DB file is not modified in
    that case — the caller can leave it for a future re-upgrade.
    """
    on_disk = await get_user_version(conn)
    if on_disk > max_known:
        raise SchemaTooNewError(on_disk=on_disk, max_known=max_known)

    for step in MIGRATIONS:
        if step.from_version < on_disk:
            continue
        if step.to_version > max_known:
            break
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await step.apply(conn)
            await set_user_version(conn, step.to_version)
        except Exception:
            await conn.rollback()
            raise
        await conn.commit()
        on_disk = step.to_version

    return on_disk
