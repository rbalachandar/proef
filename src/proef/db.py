"""The database layer the application-state stores share (SQLAlchemy Core).

`Database` wraps one engine and gives a store exactly two ways in:

    with db.read() as conn:    # a snapshot; nothing it does can write
    with db.write() as conn:   # one transaction: committed on success, rolled back on any error

Every thread and every call gets its own pooled connection, so no store needs a lock around a shared connection. On
SQLite a write transaction starts as `BEGIN IMMEDIATE`: the API, each campaign and `proef watch` all write the same
files, and a read-modify-write (read a JSON payload, change it, store it) must not interleave with another process's.
WAL lets readers run beside the writer, and a 30 s busy timeout makes a contended write wait instead of fail.

The stores speak SQLAlchemy Core (tables and expressions), not SQLite. Moving one to PostgreSQL is a change to the URL
and, for `upsert`, nothing else; the provenance ledger is a separate adapter with its own engine-specific chain append.

Schema changes are an ordered list of steps (`Database.migrate`), recorded in `PRAGMA user_version`. A tool such as
Alembic can replace that later without touching the stores.
"""
from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Table, create_engine, event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import StaticPool

BUSY_MS = 30_000

Migration = Callable[[Connection], None]


_OPEN: dict[str, Database] = {}
_OPEN_LOCK = threading.Lock()


class Database:
    @classmethod
    def open(cls, path: str | Path, migrations: Sequence[Migration] = ()) -> Database:
        """The shared Database for a file, migrated once. Stores are built often (per request); each must reuse one
        engine and pool instead of creating its own. An in-memory database is private to whoever asks for it."""
        key = str(path)
        if key == ":memory:":
            db = cls(key)
            db.migrate(migrations)
            return db
        key = str(Path(key).resolve())
        with _OPEN_LOCK:
            db = _OPEN.get(key)
            if db is not None and not Path(key).exists():     # the file was removed under us: start over on a new one
                db.close()
                db = None
            if db is None:
                db = _OPEN[key] = cls(key)
                db.migrate(migrations)
            return db

    def __init__(self, path: str | Path):
        path = str(path)
        self.path = path
        self.engine = _make_engine(path)

    # -- the two ways in ------------------------------------------------------------------------------------------
    @contextmanager
    def read(self) -> Generator[Connection]:
        with self.engine.connect() as conn:
            yield conn

    @contextmanager
    def write(self) -> Generator[Connection]:
        with self.engine.connect().execution_options(immediate=True) as conn:
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def close(self) -> None:
        self.engine.dispose()

    # -- schema versions ------------------------------------------------------------------------------------------
    def migrate(self, steps: Sequence[Migration]) -> int:
        """Apply `steps[current_version:]` in order, each in its own transaction, and record the new version.

        A step that fails changes nothing and is retried on the next open. The version is read again inside the write
        lock, because another process may have applied the step since we looked. Steps are append-only: never edit one
        that has shipped, add the next."""
        with self.read() as conn:
            current = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        for n, step in enumerate(steps[current:], start=current + 1):
            with self.write() as conn:
                if conn.exec_driver_sql("PRAGMA user_version").scalar_one() >= n:
                    continue
                step(conn)
                conn.exec_driver_sql(f"PRAGMA user_version={n}")
        return max(current, len(steps))


def upsert(conn: Connection, table: Table, values: dict[str, Any], keys: Sequence[str],
           keep: Sequence[str] = ()) -> None:
    """Insert the row, or update every column but `keys` and `keep` when one with the same `keys` exists."""
    if conn.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    elif conn.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:  # pragma: no cover
        raise NotImplementedError(f"upsert is not written for {conn.dialect.name}")
    stmt = insert(table).values(**values)
    update = {c: stmt.excluded[c] for c in values if c not in keys and c not in keep}
    conn.execute(stmt.on_conflict_do_update(index_elements=list(keys), set_=update) if update
                 else stmt.on_conflict_do_nothing(index_elements=list(keys)))


def _make_engine(path: str) -> Engine:
    if path == ":memory:":
        # one in-memory database exists per connection, so every user must share the same one
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False, "timeout": BUSY_MS / 1000})

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn: sqlite3.Connection, _record: Any) -> None:
        # the driver's own implicit BEGIN is turned off so that `begin` below decides how a transaction starts
        dbapi_conn.isolation_level = None
        cur = dbapi_conn.cursor()
        if path != ":memory:":
            cur.execute(f"PRAGMA busy_timeout={BUSY_MS}")
            for attempt in range(100):           # the first open of a new file can race on the WAL switch, which ignores the timeout
                try:
                    cur.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc) or attempt == 99:
                        raise
                    import time
                    time.sleep(0.05)
        # off, as before: the schemas declare keys that were never enforced, and `INSERT OR REPLACE` would cascade
        cur.execute("PRAGMA foreign_keys=OFF")
        cur.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Connection) -> None:
        immediate = conn.get_execution_options().get("immediate")
        conn.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")

    return engine
