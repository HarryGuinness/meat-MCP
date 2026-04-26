"""Tests for the schema initialisation, PRAGMAs, and downgrade refusal.

Migration-framework tests (v0 -> v1, multi-step ladder semantics) live in
``test_migrations.py``.
"""

from __future__ import annotations

from pathlib import Path

import aiosqlite
import pytest

from meat_mcp.storage import SCHEMA_VERSION, Repository, SchemaTooNewError
from meat_mcp.storage.schema import apply_pragmas, set_user_version


async def test_fresh_db_lands_at_current_schema_version(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "meat.db")
    try:
        assert await repo.schema_version() == SCHEMA_VERSION
        # All v1 tables must exist; spot-check the load-bearing ones.
        async with aiosqlite.connect(tmp_path / "meat.db") as conn:
            cursor = await conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
            tables = {row[0] for row in await cursor.fetchall()}
        for required in (
            "probes",
            "cooks",
            "samples",
            "events",
            "notification_dedup",
            "meta",
        ):
            assert required in tables, f"missing table {required!r}"
    finally:
        await repo.close()


async def test_pragmas_take_effect_on_a_fresh_connection(tmp_path: Path) -> None:
    db_path = tmp_path / "meat.db"
    # Open the repo once to materialise the schema and switch to WAL.
    repo = await Repository.open(db_path)
    await repo.close()

    # Open a separate connection and re-apply the per-connection PRAGMAs;
    # WAL is persistent so it should already be set.
    async with aiosqlite.connect(db_path) as conn:
        await apply_pragmas(conn)
        cursor = await conn.execute("PRAGMA journal_mode")
        journal_mode = (await cursor.fetchone())[0]
        cursor = await conn.execute("PRAGMA synchronous")
        synchronous = (await cursor.fetchone())[0]
        cursor = await conn.execute("PRAGMA foreign_keys")
        foreign_keys = (await cursor.fetchone())[0]
        cursor = await conn.execute("PRAGMA busy_timeout")
        busy_timeout = (await cursor.fetchone())[0]

    assert str(journal_mode).lower() == "wal"
    # synchronous=NORMAL == 1; FULL == 2. Plan picks NORMAL.
    assert int(synchronous) == 1
    assert int(foreign_keys) == 1
    assert int(busy_timeout) == 5_000


async def test_downgrade_refuses_to_open_a_too_new_database(tmp_path: Path) -> None:
    db_path = tmp_path / "meat.db"

    # Pretend a future build wrote schema v999.
    async with aiosqlite.connect(db_path) as conn:
        await apply_pragmas(conn)
        await set_user_version(conn, 999)
        await conn.commit()

    with pytest.raises(SchemaTooNewError) as excinfo:
        await Repository.open(db_path, max_known=SCHEMA_VERSION)

    assert excinfo.value.on_disk == 999
    assert excinfo.value.max_known == SCHEMA_VERSION

    # The DB file should be untouched on refusal — opening it again with a
    # wider max_known returns the version we wrote.
    async with aiosqlite.connect(db_path) as conn:
        cursor = await conn.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == 999
