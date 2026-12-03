"""One way to open a SQLite file, shared by every store.

Several processes write the same files (the API, each campaign, `proef watch`), so every connection gets the same
settings: WAL (readers never block the writer) and a long busy timeout. Foreign keys stay off unless a store asks for them. `locked_rows` is how a store
that shares ONE connection between threads reads: under the store's lock, fully fetched before it is released, so a
reader can never see a half-done write of another thread on that connection.

The stores keep their SQL in plain sqlite3 for now. If a store moves to another engine, this file is the only thing that
knows how a connection is configured.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any

BUSY_MS = 30_000


def connect(path: str, *, readonly: bool = False, foreign_keys: bool = False) -> sqlite3.Connection:
    """Open `path` with the settings every Proef store uses. Safe to call concurrently on a new file: the first-open
    race ("database is locked" during the WAL switch) ignores the busy timeout, so it is retried."""
    conn = sqlite3.connect(path, check_same_thread=False, timeout=BUSY_MS / 1000)
    if path == ":memory:":
        conn.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
        return conn
    for attempt in range(100):
        try:
            conn.execute(f"PRAGMA busy_timeout={BUSY_MS}")
            conn.execute("PRAGMA journal_mode=WAL")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or attempt == 99:
                raise
            time.sleep(0.05)
    # off unless asked: the existing schemas DECLARE foreign keys that were never enforced, and `INSERT OR REPLACE`
    # (a delete then an insert) would cascade-delete child rows once they are
    conn.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
    if readonly:
        conn.execute("PRAGMA query_only=ON")
    return conn


class Rows:
    """Rows already fetched: supports what callers do with a cursor (fetchone, fetchall, iteration, rowcount)."""

    def __init__(self, rows: list[tuple], rowcount: int = -1):
        self._rows = rows
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None

    def __iter__(self) -> Iterator[tuple]:
        return iter(self._rows)


def locked_rows(conn: sqlite3.Connection, lock: threading.RLock | threading.Lock, sql: str,
                args: Sequence[Any] = ()) -> Rows:
    with lock:
        cur = conn.execute(sql, args)
        return Rows(cur.fetchall(), cur.rowcount)


Migration = Callable[[sqlite3.Connection], None]


def migrate(conn: sqlite3.Connection, steps: Sequence[Migration]) -> int:
    """Apply `steps[current_version:]` in order and record the new version in `PRAGMA user_version`; returns it.

    Each step runs in its own transaction, so a step that fails leaves the version where it was and is retried on the
    next open. Steps are append-only: never edit one that has shipped, add the next."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for n, step in enumerate(steps[current:], start=current + 1):
        conn.execute("BEGIN IMMEDIATE")
        try:
            # another process may have applied this step between our read and our lock: look again, inside it
            if conn.execute("PRAGMA user_version").fetchone()[0] >= n:
                conn.rollback()
                continue
            step(conn)
            conn.execute(f"PRAGMA user_version={n}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return len(steps) if current < len(steps) else current
