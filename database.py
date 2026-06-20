"""
database.py — SQLite connection management and schema initialization.

Concurrency Strategy (READ THIS FIRST):
=========================================
SQLite does not support row-level locking or SELECT...FOR UPDATE.
Instead, we rely on two complementary mechanisms:

1. WAL (Write-Ahead Logging) mode:
   - Allows concurrent READs while a WRITE is in progress.
   - Multiple readers never block each other.

2. BEGIN IMMEDIATE transactions for write paths:
   - Acquires a reserved lock on the database file at the START of the
     transaction, before any reads happen inside it.
   - If two requests race, the second `BEGIN IMMEDIATE` blocks until the
     first transaction completes (commit or rollback).
   - This serialises all seat-check + insert operations, making overbooking
     physically impossible — the check and the write happen as one atomic unit.

3. UNIQUE constraint on (event_id, user_name):
   - Acts as a database-level idempotency guard. Even if application logic
     fails to catch a duplicate, the DB will raise IntegrityError, which we
     convert to a 409 Conflict response.

4. CHECK constraint on total_seats:
   - Enforced at the DB level so no code path can insert 0 or negative seats.
"""

import sqlite3
import logging
from contextlib import contextmanager
from pathlib import Path

DATABASE_FILE = Path(__file__).parent / "events.db"

logger = logging.getLogger(__name__)


def _new_connection() -> sqlite3.Connection:
    """Open a connection with production-safe settings."""
    conn = sqlite3.connect(
        str(DATABASE_FILE),
        timeout=30,           # wait up to 30 s for a lock (prevents instant failure under load)
        check_same_thread=False,  # we manage thread-safety ourselves via transactions
        isolation_level=None,     # autocommit OFF — we issue explicit BEGIN/COMMIT
    )
    conn.row_factory = sqlite3.Row  # rows behave like dicts

    # Performance & safety PRAGMAs (applied per-connection)
    conn.execute("PRAGMA journal_mode=WAL;")       # WAL for concurrent reads
    conn.execute("PRAGMA foreign_keys=ON;")        # enforce FK relationships
    conn.execute("PRAGMA synchronous=NORMAL;")     # good durability/speed balance
    conn.execute("PRAGMA busy_timeout=30000;")     # 30 s busy wait (belt-and-suspenders)
    return conn


@contextmanager
def get_db():
    """
    Context manager that yields a connection with a plain (deferred) transaction.
    Use for reads and non-critical writes.
    """
    conn = _new_connection()
    try:
        conn.execute("BEGIN;")
        yield conn
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


@contextmanager
def get_db_exclusive():
    """
    Context manager that yields a connection with an IMMEDIATE transaction.

    IMMEDIATE acquires a write-reservation lock before any SQL runs,
    serialising concurrent writers and eliminating the TOCTOU (time-of-check /
    time-of-use) race that causes overbooking.

    Use this for any operation that does:
        1. Read a value (e.g. current registration count)
        2. Make a decision based on it (e.g. is there a free seat?)
        3. Write a result (e.g. insert a registration row)
    """
    conn = _new_connection()
    try:
        conn.execute("BEGIN IMMEDIATE;")  # <<< key to preventing overbooking
        yield conn
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
-- events: one row per event. The UNIQUE constraint on `name` is the DB-level
-- enforcement of the "no duplicate event name" rule.
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    total_seats INTEGER NOT NULL CHECK(total_seats > 0),
    event_date  TEXT    NOT NULL,   -- stored as ISO-8601 UTC string
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CONSTRAINT uq_event_name UNIQUE (name)
);

-- registrations: one row per (event, user) pair.
-- `is_active` tracks whether the registration is live or cancelled.
-- The UNIQUE on (event_id, user_name) means the DB guarantees idempotency:
-- a second INSERT for the same pair will raise IntegrityError regardless of
-- what the application layer does.
CREATE TABLE IF NOT EXISTS registrations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    user_name    TEXT    NOT NULL,
    registered_at TEXT   NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    cancelled_at  TEXT,
    is_active    INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1)),
    CONSTRAINT uq_event_user UNIQUE (event_id, user_name)
);

-- Indexes for the queries we run most often
CREATE INDEX IF NOT EXISTS idx_reg_event_active
    ON registrations(event_id, is_active);

CREATE INDEX IF NOT EXISTS idx_reg_event_user
    ON registrations(event_id, user_name);

CREATE INDEX IF NOT EXISTS idx_events_date
    ON events(event_date);
"""


def init_db() -> None:
    """
    Create tables and indexes if they don't already exist.

    Note: executescript() issues an implicit COMMIT before running, so we
    open a plain connection here rather than using get_db() (which issues
    its own BEGIN/COMMIT that would conflict).
    """
    conn = _new_connection()
    try:
        conn.executescript(SCHEMA_SQL)   # executescript manages its own txn
    finally:
        conn.close()
    logger.info("Database initialised at %s", DATABASE_FILE)
