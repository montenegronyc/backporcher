"""Migrations must be re-runnable, and the version must be one row.

These are regressions, not hypotheticals: the v9 migration stranded the real
development database so that every CLI command crashed on connect. See
docs/solutions/migration-v9-not-idempotent.md.
"""

import sqlite3

import pytest

from src.db_migrations import _init_and_migrate_sync, _migrate_sync, _set_version
from src.db_schema import SCHEMA_V1, SCHEMA_VERSION, _get_schema_version


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "test.db"


def columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_fresh_database_lands_on_current_version(db_path):
    _init_and_migrate_sync(db_path)
    conn = sqlite3.connect(str(db_path))
    assert _get_schema_version(conn) == SCHEMA_VERSION


def test_schema_version_holds_exactly_one_row(db_path):
    _init_and_migrate_sync(db_path)
    conn = sqlite3.connect(str(db_path))
    # Every migration used to INSERT OR REPLACE its own row, and since `version`
    # is the primary key nothing was ever replaced — the table grew one row per
    # migration, which is what later broke `UPDATE schema_version SET version`.
    rows = conn.execute("SELECT version FROM schema_version").fetchall()
    assert rows == [(SCHEMA_VERSION,)]


def test_migrating_a_database_stranded_mid_v9_succeeds(db_path):
    """The exact shape of the real breakage: v9's columns applied, version not bumped.

    SQLite commits DDL immediately, so when v9's final statement failed the two
    ADD COLUMNs had already landed while the recorded version stayed at 8. Every
    later connect re-ran the migration and died on `duplicate column name`.
    """
    _init_and_migrate_sync(db_path)
    conn = sqlite3.connect(str(db_path))
    # Rewind the bookkeeping only — the columns stay, as they did on disk.
    _set_version(conn, 8)
    conn.commit()
    assert "agent" in columns(conn, "tasks")

    _migrate_sync(conn)  # must not raise

    assert _get_schema_version(conn) == SCHEMA_VERSION
    assert {"agent", "agent_fallback_count"} <= columns(conn, "tasks")


def test_migrating_twice_is_a_no_op(db_path):
    _init_and_migrate_sync(db_path)
    conn = sqlite3.connect(str(db_path))
    before = columns(conn, "tasks")

    _migrate_sync(conn)

    assert columns(conn, "tasks") == before
    assert _get_schema_version(conn) == SCHEMA_VERSION


def test_a_fresh_database_has_the_same_tables_as_a_migrated_one(tmp_path):
    """The two schema paths are two copies of one schema, and they diverge.

    The fresh-database branch of `_migrate_sync` returns early, so none of the
    `version < N` blocks run for a new database. v10's `shifts` table was added
    to the migration path only, which meant every newly created database was
    missing it and `record_shift` failed with "no such table". This compares the
    paths so the next addition cannot do the same.
    """
    fresh = tmp_path / "fresh.db"
    _init_and_migrate_sync(fresh)

    migrated = tmp_path / "migrated.db"
    conn = sqlite3.connect(str(migrated))
    conn.executescript(SCHEMA_V1)
    _migrate_sync(conn)
    conn.commit()

    def tables(connection):
        rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {r[0] for r in rows if not r[0].startswith("sqlite_")}

    fresh_tables = tables(sqlite3.connect(str(fresh)))
    migrated_tables = tables(conn)

    assert fresh_tables == migrated_tables, (
        f"only in fresh: {fresh_tables - migrated_tables}; only in migrated: {migrated_tables - fresh_tables}"
    )
