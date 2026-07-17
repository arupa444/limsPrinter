"""SQLite helpers for the hub (same concurrency pattern as simulator/app.py):
short-lived connections, WAL + busy_timeout so 60 concurrent uploads never see
"database is locked", and every blocking call runs off the event loop via
starlette's threadpool.
"""

import sqlite3

from starlette.concurrency import run_in_threadpool

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  device_name TEXT NOT NULL,
  printed_by TEXT,
  printer TEXT,
  docname TEXT,
  registration_number TEXT,
  test TEXT,
  stored_path TEXT NOT NULL,
  size INTEGER,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt TEXT,
  last_error TEXT,
  printed_at TEXT,
  received_at TEXT NOT NULL,
  sent_at TEXT
);
CREATE TABLE IF NOT EXISTS devices (
  device_name TEXT PRIMARY KEY,
  password TEXT NOT NULL,
  registered_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS tests (
  name TEXT PRIMARY KEY COLLATE NOCASE,
  created_at TEXT
);
"""


def connect(path):
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(path):
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def run_sync(path, fn):
    """Open a connection, run fn(conn), commit, close (blocking)."""
    conn = connect(path)
    try:
        result = fn(conn)
        conn.commit()
        return result
    finally:
        conn.close()


async def run_db(path, fn):
    """Await a blocking DB operation off the event loop."""
    return await run_in_threadpool(run_sync, path, fn)
