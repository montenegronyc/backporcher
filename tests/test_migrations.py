"""Migrations must be re-runnable, and the version must be one row.

These are regressions, not hypotheticals: the v9 migration stranded the real
development database so that every CLI command crashed on connect. See
docs/solutions/migration-v9-not-idempotent.md.
"""

import sqlite3

import pytest

from src.db_migrations import _init_and_migrate_sync, _migrate_sync, _set_version
from src.db_schema import SCHEMA_VERSION, _get_schema_version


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

    assert _get_schema_version(conn) == 9
    assert {"agent", "agent_fallback_count"} <= columns(conn, "tasks")


def test_migrating_twice_is_a_no_op(db_path):
    _init_and_migrate_sync(db_path)
    conn = sqlite3.connect(str(db_path))
    before = columns(conn, "tasks")

    _migrate_sync(conn)

    assert columns(conn, "tasks") == before
    assert _get_schema_version(conn) == SCHEMA_VERSION
