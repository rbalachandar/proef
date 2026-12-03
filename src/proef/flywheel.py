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

import time
from typing import Any

from sqlalchemy import Column, Float, MetaData, Table, Text, func, insert, inspect, select, text
from sqlalchemy.engine import Connection

from proef.db import Database

metadata = MetaData()

outcomes = Table(
    "outcomes", metadata,
    Column("ts", Float, nullable=False),
    Column("problem_id", Text),
    Column("candidate", Text, nullable=False),
    Column("family", Text),
    Column("assay", Text),
    Column("outcome", Text, nullable=False),
    Column("observed", Float),
    Column("ci_low", Float),
    Column("ci_high", Float),
    Column("threshold", Float),
    Column("evidence_run", Text))


def _m1_outcomes(conn: Connection) -> None:
    metadata.create_all(conn)


def _m2_threshold_and_evidence(conn: Connection) -> None:
    """Stores made before these columns existed get them; a store that already has them is left alone."""
    have = {c["name"] for c in inspect(conn).get_columns("outcomes")}
    for col, decl in (("threshold", "REAL"), ("evidence_run", "TEXT")):
        if col not in have:
            conn.execute(text(f"ALTER TABLE outcomes ADD COLUMN {col} {decl}"))


MIGRATIONS = [_m1_outcomes, _m2_threshold_and_evidence]


class Flywheel:
    def __init__(self, path: str | None = ".data/flywheel.db"):
        self.db: Database | None = None if path is None else Database.open(path, MIGRATIONS)

    # -- write side -----------------------------------------------------------

    def submit(self, candidate: str, family: str | None, assay: str,
               outcome: str, observed: float | None = None,
               ci: tuple | None = None, problem_id: str | None = None,
               threshold: float | None = None,
               evidence_run: str | None = None) -> None:
        if self.db is None or outcome == "tested":
            return
        with self.db.write() as c:
            c.execute(insert(outcomes).values(
                ts=time.time(), problem_id=problem_id, candidate=candidate, family=family or "unassigned",
                assay=assay, outcome=outcome, observed=observed,
                ci_low=ci[0] if ci else None, ci_high=ci[1] if ci else None,
                threshold=threshold, evidence_run=evidence_run))

    # -- read side --------------------------------------------------------------

    def negative_summary(self, problem_id: str | None = None,
                         limit: int = 20) -> list[dict[str, Any]]:
        if self.db is None:
            return []
        t = outcomes.c
        q = (select(t.candidate, t.family, t.assay, t.outcome, t.observed, t.ts, t.ci_low, t.ci_high, t.threshold,
                    t.evidence_run).where(t.outcome.in_(("invalidated", "refuted"))))
        if problem_id:
            q = q.where(t.problem_id == problem_id)
        with self.db.read() as c:
            rows = c.execute(q.order_by(t.ts.desc()).limit(limit)).all()
        return [{"candidate": r.candidate, "family": r.family, "assay": r.assay, "outcome": r.outcome,
                 "observed": r.observed, "ts": r.ts, "ci_low": r.ci_low, "ci_high": r.ci_high,
                 "threshold": r.threshold, "evidence_run": r.evidence_run} for r in rows]

    def family_prior(self, family: str | None) -> float:
        """Multiplicative prior in [0.5, 1.5]: what does history say about
        this mechanistic family? Neutral (1.0) when unseen."""
        if self.db is None or not family:
            return 1.0
        with self.db.read() as c:
            counts = dict(c.execute(select(outcomes.c.outcome, func.count()).where(outcomes.c.family == family)
                                    .group_by(outcomes.c.outcome)).all())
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
