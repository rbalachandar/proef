"""The flywheel — negative results are data.

Every verdict (validated / invalidated / inconclusive) is submitted here.
Future campaigns consult it twice:

1. the hypothesis AGENT is shown what the lab already ruled out (prompt
   context — don't re-propose dead mechanisms), and
2. the portfolio SCORER gets a family prior (families that keep failing are
   discounted; families that win are favored).

Backed by a small local SQLite table — append-only submissions, no
durability theater (this is a hint store, provenance remains the record).
"""
from __future__ import annotations

import sqlite3
import threading

import time
from typing import Any

from proef.sqlite_util import Rows, connect, locked_rows, migrate


def _m1_outcomes(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS outcomes (
            ts REAL NOT NULL,
            problem_id TEXT,
            candidate TEXT NOT NULL,
            family TEXT,
            assay TEXT,
            outcome TEXT NOT NULL,
            observed REAL,
            ci_low REAL,
            ci_high REAL
        )""")


def _m2_threshold_and_evidence(conn: sqlite3.Connection) -> None:
    """Stores made before these columns existed get them; a store that already has them is left alone."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(outcomes)")}
    for col, decl in (("threshold", "REAL"), ("evidence_run", "TEXT")):
        if col not in have:
            conn.execute(f"ALTER TABLE outcomes ADD COLUMN {col} {decl}")


MIGRATIONS = [_m1_outcomes, _m2_threshold_and_evidence]


class Flywheel:
    def __init__(self, path: str | None = ".data/flywheel.db"):
        self._lock = threading.RLock()
        if path is None:
            self._conn = None
            return
        import os
        if os.path.dirname(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        self._conn = connect(path)
        migrate(self._conn, MIGRATIONS)

    # -- write side -----------------------------------------------------------

    def submit(self, candidate: str, family: str | None, assay: str,
               outcome: str, observed: float | None = None,
               ci: tuple | None = None, problem_id: str | None = None,
               threshold: float | None = None,
               evidence_run: str | None = None) -> None:
        if self._conn is None or outcome == "tested":
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO outcomes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), problem_id, candidate, family or "unassigned",
                 assay, outcome, observed,
                 ci[0] if ci else None, ci[1] if ci else None,
                 threshold, evidence_run))
            self._conn.commit()

    # -- read side --------------------------------------------------------------

    def _read(self, sql: str, args: tuple = ()) -> Rows:
        return locked_rows(self._conn, self._lock, sql, args)

    def negative_summary(self, problem_id: str | None = None,
                         limit: int = 20) -> list[dict[str, Any]]:
        q = ("SELECT candidate, family, assay, outcome, observed, ts, "
             "ci_low, ci_high, threshold, evidence_run "
             "FROM outcomes WHERE outcome IN ('invalidated','refuted')")
        args: list = []
        if problem_id:
            q += " AND problem_id = ?"
            args.append(problem_id)
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        rows = self._read(q, args).fetchall()
        return [{"candidate": c, "family": f, "assay": a, "outcome": o,
                 "observed": obs, "ts": ts, "ci_low": clo, "ci_high": chi,
                 "threshold": thr, "evidence_run": run}
                for c, f, a, o, obs, ts, clo, chi, thr, run in rows]

    def family_prior(self, family: str | None) -> float:
        """Multiplicative prior in [0.5, 1.5]: what does history say about
        this mechanistic family? Neutral (1.0) when unseen."""
        if self._conn is None or not family:
            return 1.0
        rows = self._read(
            "SELECT outcome, COUNT(*) FROM outcomes WHERE family=? "
            "GROUP BY outcome", (family,)).fetchall()
        counts = dict(rows)
        good = counts.get("validated", 0) + counts.get("confirmed", 0)
        bad = counts.get("invalidated", 0) + counts.get("refuted", 0)
        if good + bad == 0:
            return 1.0
        rate = good / (good + bad)
        return round(0.5 + rate, 3)

    def prior_bonus(self, family: str | None) -> float:
        """Additive portfolio bonus: unseen neutral, all-win +0.15,
        all-fail -0.15 — enough to steer, not to silence a strong score."""
        p = self.family_prior(family)
        return round((p - 1.0) * 0.3, 4)

    def prompt_context(self, limit: int = 10) -> str:
        """The block injected into the hypothesis-agent prompt."""
        negs = self.negative_summary(limit=limit)
        if not negs:
            return ""
        lines = [f"- {n['candidate']} ({n['family']} family, {n['assay']}): "
                 f"{n['outcome']}"
                 + (f" — observed IC50 {n['observed']:.1f} µM"
                    if n.get("observed") else "")
                 for n in negs]
        return ("ALREADY RULED OUT BY THE LAB (do NOT re-propose these "
                "candidates or near-clones of their mechanisms):\n"
                + "\n".join(lines))
