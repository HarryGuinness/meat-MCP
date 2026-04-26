"""Synthetic migration-framework tests.

v0.1 ships with only one migration (v0 -> v1). The point of this file is to
exercise the migration *framework* end-to-end — applying a step under a
single transaction, bumping ``user_version`` as the last statement, and
short-circuiting if the on-disk version is already current — so the v1 -> v2
path that lands in v0.2 isn't first-tested in production.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import aiosqlite

from meat_mcp.storage import SCHEMA_VERSION, Repository
from meat_mcp.storage.schema import (
    MIGRATIONS,
    apply_pragmas,
    get_user_version,
    migrate,
)


async def test_v0_to_v1_migration_applies_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "meat.db"

    # Fake "v0": a database with no application tables and user_version=0.
    async with aiosqlite.connect(db_path) as conn:
        await apply_pragmas(conn)
        # Drop nothing — just confirm starting state.
        version = await get_user_version(conn)
        assert version == 0

    # Now run migrate() against that DB. With only one step in MIGRATIONS,
    # this exercises the framework: BEGIN IMMEDIATE, apply DDL, set version,
    # commit.
    async with aiosqlite.connect(db_path) as conn:
        await apply_pragmas(conn)
        version = await migrate(conn)
        assert version == SCHEMA_VERSION

        # Schema landed.
        cursor = await conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )
        tables = {row[0] for row in await cursor.fetchall()}
        assert {"probes", "cooks", "samples", "events", "notification_dedup", "meta"} <= tables


async def test_migrate_is_idempotent_when_already_current(tmp_path: Path) -> None:
    db_path = tmp_path / "meat.db"
    repo = await Repository.open(db_path)
    await repo.close()

    # Re-running migrate against a fresh v1 DB should be a no-op (nothing in
    # MIGRATIONS has from_version >= SCHEMA_VERSION).
    async with aiosqlite.connect(db_path) as conn:
        await apply_pragmas(conn)
        version = await migrate(conn)
        assert version == SCHEMA_VERSION


async def test_migrations_list_is_well_formed() -> None:
    # Each step must hand off to the next: the to_version of step N must
    # equal the from_version of step N+1, with no gaps. This protects future
    # contributors adding v1 -> v2 from accidentally skipping a version.
    for prev, next_ in itertools.pairwise(MIGRATIONS):
        assert prev.to_version == next_.from_version, (
            f"migration ladder gap between v{prev.to_version} and v{next_.from_version}"
        )
    # And the final step must take us up to SCHEMA_VERSION.
    assert MIGRATIONS[-1].to_version == SCHEMA_VERSION
