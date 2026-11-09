---
title: Migration v9 stranded the database so every CLI command crashed
date: 2026-11-09
tags: [sqlite, migrations, idempotency, cli]
severity: high
---

# Problem

Every `backporcher` CLI command exited 1 on connect:

```
sqlite3.OperationalError: duplicate column name: agent
  File "src/db_migrations.py", line 240, in _migrate_sync
    cur.execute("ALTER TABLE tasks ADD COLUMN agent TEXT NOT NULL DEFAULT 'claude'")
```

The `tasks` table already had both `agent` and `agent_fallback_count`, yet
`schema_version` reported 8, so the v9 block ran again on every connect and died
on its first statement. There was no way out short of editing the database by
hand. Five tests in `tests/test_cli.py` had been failing on this and were being
read as "CLI tests are flaky on macOS".

# Root Cause

Two defects compounding.

**1. The version table had more than one row.** Every migration ended with

```python
conn.execute("INSERT OR REPLACE INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
```

`version` is the primary key, so `OR REPLACE` had nothing to replace — each
distinct value simply inserted another row. The real database held both `7` and
`8`. Readers took `MAX(version)`, so this stayed invisible.

**2. v9 was not idempotent, and it wrote the version with an UPDATE.**

```python
cur.execute("ALTER TABLE tasks ADD COLUMN agent ...")          # DDL: commits immediately
cur.execute("ALTER TABLE tasks ADD COLUMN agent_fallback_count ...")
cur.execute("UPDATE schema_version SET version = 9")           # two rows -> both become 9 -> UNIQUE fails
```

SQLite commits DDL right away, so both columns landed. Then the `UPDATE` tried
to set *every* row to 9, collided on the primary key, and raised. Nothing rolled
back the columns. The database was now permanently in a state the migration
could not re-enter: columns present, version 8, first statement fatal.

# Solution

Two helpers, and every call site routed through them.

```python
def _set_version(conn, version: int) -> None:
    """Record *version* as THE schema version — one row, always."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))


def _add_column(conn, table: str, column: str, decl: str) -> None:
    """ADD COLUMN, tolerating a column that is already there."""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e):
            raise
```

v8 had already been doing the `try/except` dance inline for its own `ALTER`;
v9 simply did not. Running the fixed migration against the stranded database
bumped it to 9 and left the columns alone.

# Prevention

`tests/test_migrations.py` reconstructs the exact stranded shape — v9's columns
applied, version rewound to 8 — and asserts the migration does not raise. It was
confirmed to FAIL against the unfixed code with the same
`duplicate column name: agent`, which is the only reason to trust that it passes
now. It also asserts `schema_version` holds exactly one row.

The durable rule: **a migration that cannot be run twice will strand a database
the first time anything after it fails.** Any DDL in a migration goes through
`_add_column` (or an equivalent guard), and the version is written with
`_set_version`, never a bare `UPDATE`.

Still open, deliberately out of scope: each block records `SCHEMA_VERSION`
rather than its own version, so a partial migration can claim to be current.
Worth fixing before schema v10 adds the harness tables.

# Related

- `docs/harness-merge-plan.md` — this surfaced during Phase 1 of the harness merge.
- `docs/solutions/aiosqlite-commit-visibility-race.md` — the other place this
  schema's concurrency assumptions bit.
