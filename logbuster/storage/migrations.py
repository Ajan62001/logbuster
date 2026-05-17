"""Schema versioning & migration — §8 of storage_design.md.

- ``meta.schema_version`` is an integer, starts at 1 (see ``schema.py``).
- Migrations are forward-only Python functions ``migrate_N_to_N+1(conn)``.
- On open, if DB version < code version, migrations run in sequence inside a
  single transaction; on any failure the transaction rolls back and the run
  aborts loudly (principle 6 — a failed schema change is fatal).
- If DB version > code version, refuse to open (``StorageVersionError``).
  Never silently corrupt with an older binary.

v2 (orchestration_design.md §7.1) is the first real migration: it adds the
``pending_targets`` table so a budget-exhausted run can be resumed with
``logagent continue``. ``_m1_to_2`` uses ``CREATE TABLE IF NOT EXISTS`` so a
re-applied/partially-migrated DB is idempotent (principle 4), and runs inside
``apply``'s single transaction so a failure rolls back and leaves the DB at
v1 (principle 6 — a failed schema change is fatal, never half-applied).
"""

from __future__ import annotations

import sqlite3
from typing import Callable

from .schema import SCHEMA_VERSION, StorageError, StorageVersionError

# Registry: version N -> function taking N's schema to N+1's. Forward-only.
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {}


def _m1_to_2(conn: sqlite3.Connection) -> None:
    """v1 → v2: add ``pending_targets`` (orchestration §7.1). ``IF NOT
    EXISTS`` keeps it idempotent for a fresh-v2 DB that already has the table
    from ``EPISODIC_DDL`` (the noop/round-trip tests exercise exactly this)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS pending_targets ("
        "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
        "kind TEXT NOT NULL, "
        "primary_event_id INTEGER, "
        "primary_template_id INTEGER, "
        "stage TEXT, "
        "line_no INTEGER, "
        "message_id TEXT, "
        "triggered_by_finding_id TEXT, "
        "created_at TEXT NOT NULL)")


MIGRATIONS[1] = _m1_to_2


def read_version(conn: sqlite3.Connection) -> int:
    """The DB's recorded ``meta.schema_version``. A DB without the row is
    treated as un-versioned and is an error (the DAO writes it at create)."""
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.Error as e:
        raise StorageError(f"cannot read schema_version: {e!r}") from e
    if row is None:
        raise StorageError("meta.schema_version missing — corrupt or "
                            "non-logbuster DB")
    return int(row[0])


def apply(conn: sqlite3.Connection, db_version: int,
          code_version: int = SCHEMA_VERSION) -> int:
    """Reconcile ``db_version`` forward to ``code_version``.

    Returns the resulting version. Refuses a newer DB; runs the registered
    migrations atomically for an older one. Equal versions are a no-op.
    """
    if db_version == code_version:
        return db_version
    if db_version > code_version:                       # §8: refuse, never
        raise StorageVersionError(                      # silently corrupt
            f"DB schema_version {db_version} is newer than this code's "
            f"{code_version}; upgrade logbuster or use a different DB")

    # Older DB: walk N -> N+1 inside one transaction (principle 6).
    try:
        with conn:                                      # atomic; rolls back
            v = db_version
            while v < code_version:
                mig = MIGRATIONS.get(v)
                if mig is None:
                    raise StorageError(
                        f"no migration registered for schema {v} -> {v + 1}")
                mig(conn)
                v += 1
            conn.execute(
                "UPDATE meta SET value=? WHERE key='schema_version'",
                (str(code_version),))
    except StorageError:
        raise
    except sqlite3.Error as e:
        raise StorageError(
            f"migration {db_version} -> {code_version} failed, rolled "
            f"back, DB left at {db_version}: {e!r}") from e
    return code_version
