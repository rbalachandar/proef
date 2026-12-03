"""SQLite provenance store — hash-chained, append-only (P5). Default store."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time

from proef.core.contracts import ProvenanceRecord


class SqliteProvenanceStore:
    name = "sqlite"

    def __init__(self, path: str = ":memory:"):
        self._conn = sqlite3.connect(path, check_same_thread=False,
                                     timeout=30)
        self._lock = threading.Lock()
        def _init() -> None:
            if path != ":memory:":
                # several processes (API, CLI, watch) append to one file: WAL +
                # a busy timeout keep writers from failing under contention
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS provenance (
                    record_id TEXT PRIMARY KEY,
                    branch_id TEXT NOT NULL,
                    artifact_id TEXT,
                    created_at REAL NOT NULL,
                    record_hash TEXT,
                    payload TEXT NOT NULL
                )"""
            )
            # schema marker: v2 = full-record hash. A DB written before it has
            # records that can never verify; refuse loudly instead of reporting
            # every record as tampered
            uv = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if uv == 0:
                n = self._conn.execute(
                    "SELECT COUNT(*) FROM provenance").fetchone()[0]
                if n:
                    raise RuntimeError(
                        "this provenance DB predates the full-record hash "
                        "(schema v2); run `make reset-data` (backs up first) or "
                        "point PROEF at a fresh DB")
                self._conn.execute("PRAGMA user_version = 2")
            # every read of a campaign is "the records of this branch": without an index each one scans the whole ledger
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_provenance_branch ON provenance(branch_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_provenance_artifact ON provenance(artifact_id)")
            # append-only is enforced by the DATABASE, not by convention:
            # UPDATE/DELETE abort at the engine level, so even a bug (or an
            # adb shell session) cannot rewrite history without an error
            self._conn.executescript("""
                CREATE TRIGGER IF NOT EXISTS provenance_no_update
                BEFORE UPDATE ON provenance
                BEGIN SELECT RAISE(ABORT, 'provenance is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS provenance_no_delete
                BEFORE DELETE ON provenance
                BEGIN SELECT RAISE(ABORT, 'provenance is append-only'); END;
            """)
            self._conn.commit()

        # concurrent first-opens (API + CLI + watch) can hit "database is
        # locked" during the WAL switch / DDL, which ignores busy_timeout
        for attempt in range(100):
            try:
                _init()
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or attempt == 99:
                    raise
                time.sleep(0.05)

        # READS use their own connection. On one shared connection a reader sees the rows of a write another thread has
        # not committed yet (and rolls back); a separate WAL connection only ever sees committed data, and a writer
        # waiting for the file lock never stalls a reader. An in-memory database cannot be opened twice, so there the
        # reads share the writer's connection and take its lock instead.
        if path == ":memory:":
            self._rconn, self._rlock = self._conn, self._lock
        else:
            self._rconn = sqlite3.connect(path, check_same_thread=False, timeout=30)
            self._rconn.execute("PRAGMA query_only=ON")
            self._rlock = threading.Lock()

    def _read(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._rlock:
            return self._rconn.execute(sql, args).fetchall()

    def append(self, record: ProvenanceRecord) -> ProvenanceRecord:
        with self._lock:
            # one write transaction around "read prev -> insert": without it
            # two processes can both read the same prev and fork the chain
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                prev = self._conn.execute(
                    "SELECT record_hash FROM provenance WHERE branch_id=? "
                    "ORDER BY rowid DESC LIMIT 1",
                    (record.envelope.experiment_branch_id,),
                ).fetchone()
                record.prev_record_hash = prev[0] if prev else None
                record.record_hash = self._hash(record)
                self._conn.execute(
                    "INSERT INTO provenance VALUES (?,?,?,?,?,?)",
                    (
                        record.record_id,
                        record.envelope.experiment_branch_id,
                        record.artifact.artifact_id if record.artifact else None,
                        record.envelope.created_at,
                        record.record_hash,
                        record.model_dump_json(),
                    ),
                )
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
        return record

    def close(self) -> None:
        if self._rconn is not self._conn:
            self._rconn.close()
        self._conn.close()

    def lineage(self, artifact_id: str) -> list[ProvenanceRecord]:
        rows = self._read(
            "SELECT payload FROM provenance WHERE artifact_id=? ORDER BY created_at, rowid",
            (artifact_id,))
        return [ProvenanceRecord.model_validate_json(r[0]) for r in rows]

    def branches(self) -> list[str]:
        rows = self._read(
            "SELECT DISTINCT branch_id FROM provenance ORDER BY branch_id")
        return [r[0] for r in rows]

    def recent_records(self, limit: int = 15) -> list[ProvenanceRecord]:
        rows = self._read(
            "SELECT payload FROM provenance ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,))
        recs = [ProvenanceRecord.model_validate_json(r[0]) for r in rows]
        return list(reversed(recs))

    def branch_records(self, branch_id: str) -> list[ProvenanceRecord]:
        rows = self._read(
            "SELECT payload FROM provenance WHERE branch_id=? ORDER BY rowid",
            (branch_id,))
        return [ProvenanceRecord.model_validate_json(r[0]) for r in rows]

    def branch_version(self, branch_id: str) -> int:
        """A number that changes whenever a record is added to the branch (the ledger is append-only, so the highest
        row id only grows). Cheap: lets a reader tell that nothing new has been written without reading the branch."""
        return self._read("SELECT COALESCE(MAX(rowid), 0) FROM provenance WHERE branch_id=?", (branch_id,))[0][0]

    def record_count(self) -> int:
        return self._read("SELECT COUNT(*) FROM provenance")[0][0]

    def branch_counts(self) -> list[tuple[str, int]]:
        """(branch id, number of records) for every branch."""
        return [(b, n) for b, n in self._read("SELECT branch_id, COUNT(*) FROM provenance GROUP BY branch_id")]

    def verify_chain(self, branch_id: str | None = None) -> list[dict]:
        """RECOMPUTE every record hash from its stored payload and re-link
        the chain. A hash proves nothing unless someone checks it — this is
        that someone, on the read path.

        Returns [] when the chain is sound; otherwise one entry per bad
        record: {record_id, branch, event, problem}, problem being
          'payload-tampered'   content no longer hashes to its stored hash
          'column-tampered'    the hash COLUMN diverges from the payload
          'prev-mismatch'      the prev link does not point at the record
                               before it in this branch
        What this CANNOT catch, stated honestly: a rewrite that updates
        payload, column and links all consistently — that is the job of
        `proef anchor` (an external Merkle root you published elsewhere)."""
        sql = ("SELECT record_id, branch_id, record_hash, payload "
               "FROM provenance")
        args: tuple = ()
        if branch_id is not None:
            sql += " WHERE branch_id=?"
            args = (branch_id,)
        rows = self._read(sql + " ORDER BY branch_id, rowid", args)
        problems: list[dict] = []
        last_by_branch: dict[str, str | None] = {}
        for rid, br, col_hash, payload in rows:
            rec = ProvenanceRecord.model_validate_json(payload)
            entry = {"record_id": rid, "branch": br,
                     "event": rec.event_type.value}
            recomputed = self._hash(rec)
            if recomputed != rec.record_hash:
                problems.append({**entry, "problem": "payload-tampered",
                                 "detail": "content does not hash to the "
                                           "record's own hash"})
                stored = rec.record_hash
            elif col_hash != rec.record_hash:
                problems.append({**entry, "problem": "column-tampered",
                                 "detail": "hash column diverges from the "
                                           "payload's hash"})
                stored = rec.record_hash
            else:
                stored = col_hash
            expected = last_by_branch.get(br)
            if (rec.prev_record_hash or None) != expected:
                problems.append({**entry, "problem": "prev-mismatch",
                                 "detail": "prev link does not match the "
                                           "preceding record"})
            last_by_branch[br] = stored
        return problems

    @staticmethod
    def _hash(record: ProvenanceRecord) -> str:
        """Hash of the WHOLE record (everything but the hash itself), so an
        edit to the actor, inputs or branch is detected, not just the
        decision payload."""
        material = json.dumps(
            record.model_dump(mode="json", exclude={"record_hash"}),
            sort_keys=True, default=str)
        return hashlib.sha256(material.encode()).hexdigest()


_STORES: dict[str, SqliteProvenanceStore] = {}
_STORES_LOCK = threading.Lock()


def get_store(path: str) -> SqliteProvenanceStore:
    """Shared per-path store: callers that used to open a fresh connection
    per event (wizard chain, read models) reuse one instead of leaking."""
    if str(path) == ":memory:":
        return SqliteProvenanceStore(":memory:")
    key = os.path.abspath(str(path))     # relative paths depend on the cwd
    with _STORES_LOCK:
        st = _STORES.get(key)
        if st is None or not os.path.exists(key):   # file deleted -> reopen
            st = _STORES[key] = SqliteProvenanceStore(key)
        return st
