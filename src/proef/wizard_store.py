"""Persistent application state for the workbench: experiments, programs, campaign specs, wizard and analysis sessions.

The wizard saves each experiment after every step, so an experiment defined today can be resumed next week. Status
only moves forward. All of it lives in one SQLite file (`.data/wizard.db`) behind this class, written with SQLAlchemy
Core through `proef.db`, so no other module touches SQL or a connection (the provenance ledger is a separate store).
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import (Column, Float, ForeignKey, Integer, MetaData, Table, Text, delete, func, insert, select,
                        update)
from sqlalchemy.engine import Connection

from proef.db import Database, upsert
from proef.paths import DATA_DIR

DB_PATH = DATA_DIR / "wizard.db"

# ordered; index = wizard step to resume from (1-based, +2 for steps 3..6)
STATUSES = ["defining", "designing", "readiness_ok", "ready_blocked",
            "executing", "results_uploaded", "verdict_recorded",
            "completed", "failed", "interrupted"]

metadata = MetaData()

experiments = Table(
    "experiments", metadata,
    Column("id", Text, primary_key=True),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    Column("status", Text, nullable=False),
    Column("question", Text, nullable=False),
    Column("payload", Text, nullable=False))

programs = Table(
    "programs", metadata,
    Column("slug", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("doc", Text, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False))

meta = Table(
    "meta", metadata,
    Column("key", Text, primary_key=True),
    Column("value", Text, nullable=False))

campaign_specs = Table(
    "campaign_specs", metadata,
    Column("experiment_id", Text, ForeignKey("experiments.id", ondelete="CASCADE"), primary_key=True),
    Column("program_slug", Text, ForeignKey("programs.slug")),
    Column("objective", Text, nullable=False),
    Column("constraints_json", Text),
    Column("success_metric", Text),
    Column("k", Integer),
    Column("rounds", Integer),
    Column("autonomy", Text),
    Column("hypothesis_source", Text),
    Column("n_candidates", Integer),
    Column("modality", Text),
    Column("created_at", Float, nullable=False))

program_experiments = Table(
    "program_experiments", metadata,
    Column("program_slug", Text, ForeignKey("programs.slug", ondelete="CASCADE"), primary_key=True),
    Column("experiment_id", Text, primary_key=True),
    Column("role", Text, nullable=False, server_default="leaf"),
    Column("campaign_root", Text),
    Column("question", Text),
    Column("status", Text),
    Column("created_at", Float, nullable=False))

wizard_sessions = Table(
    "wizard_sessions", metadata,
    Column("id", Text, primary_key=True),
    Column("eid", Text),
    Column("step", Integer, nullable=False),
    Column("doc", Text, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False))

analysis_sessions = Table(
    "analysis_sessions", metadata,
    Column("id", Text, primary_key=True),
    Column("profile", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("revision", Integer, nullable=False, server_default="1"),
    Column("doc", Text, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False))

_ARCHIVED = '%"archived": true%'


# -- schema versions (ordered, append-only; see proef.db) -----------------------------------------------------------
def _m1_create_tables(conn: Connection) -> None:
    metadata.create_all(conn)                      # only the tables that are missing: existing files keep their data


def _m2_backfill_program_ids(conn: Connection) -> None:
    """One-time: mint PRG-00N ids for programs created before the counter existed, in creation order."""
    rows = conn.execute(select(programs.c.slug, programs.c.doc).order_by(programs.c.created_at)).all()
    seq = 0
    for _slug, doc in rows:
        pid = json.loads(doc).get("program_id")
        if pid:
            seq = max(seq, int(pid.split("-")[1]))
    for slug, doc in rows:
        d = json.loads(doc)
        if d.get("program_id"):
            continue
        seq += 1
        d["program_id"] = f"PRG-{seq:03d}"
        conn.execute(update(programs).where(programs.c.slug == slug).values(doc=json.dumps(d)))
    if seq:
        upsert(conn, meta, {"key": "program_seq", "value": str(seq)}, ["key"])


MIGRATIONS = [_m1_create_tables, _m2_backfill_program_ids]


class WizardStore:
    def __init__(self, path: Path | str = DB_PATH):
        self.db = Database.open(path, MIGRATIONS)

    @staticmethod
    def _row(r) -> dict:
        return {"id": r.id, "created_at": r.created_at, "updated_at": r.updated_at,
                "status": r.status, "question": r.question, "payload": json.loads(r.payload)}

    # -- experiments ------------------------------------------------------------------------------------------------
    def create(self, question: str, claim: str, target: str, eid: str | None = None) -> str:
        eid = eid or uuid.uuid4().hex[:12]
        now = time.time()
        payload = {"problem": {"question": question, "claim": claim, "target": target}}
        with self.db.write() as c:
            upsert(c, experiments, {"id": eid, "created_at": now, "updated_at": now, "status": "defining",
                                    "question": question, "payload": json.dumps(payload)}, ["id"])
        return eid

    def register_agent(self, eid: str, objective: str, log: str, autonomy: str = "act", pid: int | None = None,
                       status: str = "executing", program: str | None = None) -> str:
        """One registry: agent-driven experiments live in the same table as wizard-defined ones, tagged by origin
        (and program when launched from one)."""
        now = time.time()
        payload: dict[str, Any] = {"agent": {"log": log, "autonomy": autonomy, "pid": pid, "problem_id": None}}
        if program:
            payload["program"] = program
        with self.db.write() as c:
            upsert(c, experiments, {"id": eid, "created_at": now, "updated_at": now, "status": status,
                                    "question": objective, "payload": json.dumps(payload)}, ["id"])
        return eid

    def _edit_payload(self, c: Connection, eid: str, edit) -> bool:
        """Read the stored payload, let `edit(payload)` change it, store it. Inside a write transaction, so another
        process's edit cannot land between the read and the write (the campaign writes its problem id into the same
        payload the API updates)."""
        raw = c.execute(select(experiments.c.payload).where(experiments.c.id == eid)).scalar()
        if raw is None:
            return False
        payload = json.loads(raw)
        if edit(payload) is False:
            return False
        c.execute(update(experiments).where(experiments.c.id == eid)
                  .values(payload=json.dumps(payload, default=str), updated_at=time.time()))
        return True

    def set_agent_pid(self, eid: str, pid: int) -> None:
        """Record the process that runs an agent campaign, keeping what the campaign has written there since."""
        with self.db.write() as c:
            self._edit_payload(c, eid, lambda p: p.setdefault("agent", {}).__setitem__("pid", pid))

    def link_problem(self, eid: str, problem_id: str) -> None:
        def edit(p: dict) -> bool:
            if p.get("agent") is None:
                return False
            p["agent"]["problem_id"] = problem_id
            return True
        with self.db.write() as c:
            self._edit_payload(c, eid, edit)

    def set_status(self, eid: str, status: str) -> None:
        with self.db.write() as c:
            c.execute(update(experiments).where(experiments.c.id == eid).values(status=status, updated_at=time.time()))

    def set_question(self, eid: str, question: str) -> None:
        """Retitle: question is a column, not payload fields."""
        with self.db.write() as c:
            c.execute(update(experiments).where(experiments.c.id == eid).values(question=question, updated_at=time.time()))

    def update(self, eid: str, status: str, **fields) -> None:
        if status not in STATUSES:        # not an assert: those vanish under `python -O`
            raise ValueError(f"unknown status {status!r}")
        with self.db.write() as c:
            raw = c.execute(select(experiments.c.payload).where(experiments.c.id == eid)).scalar()
            if raw is None:
                raise KeyError(eid)
            payload = json.loads(raw)
            payload.update(fields)
            c.execute(update(experiments).where(experiments.c.id == eid)
                      .values(status=status, payload=json.dumps(payload, default=str), updated_at=time.time()))

    def get(self, eid: str) -> dict | None:
        with self.db.read() as c:
            r = c.execute(select(experiments).where(experiments.c.id == eid)).first()
        return self._row(r) if r else None

    def _visible(self, *where, limit: int | None = None) -> list[dict]:
        q = (select(experiments).where(*where, experiments.c.payload.not_like(_ARCHIVED))
             .order_by(experiments.c.updated_at.desc()))
        if limit is not None:
            q = q.limit(limit)
        with self.db.read() as c:
            return [self._row(r) for r in c.execute(q)]

    def ongoing(self) -> list[dict]:
        return self._visible(experiments.c.status != "verdict_recorded")

    def finished(self, limit: int = 20) -> list[dict]:
        return self._visible(experiments.c.status == "verdict_recorded", limit=limit)

    def archived(self, limit: int = 100) -> list[dict]:
        q = (select(experiments).where(experiments.c.payload.like(_ARCHIVED))
             .order_by(experiments.c.updated_at.desc()).limit(limit))
        with self.db.read() as c:
            return [self._row(r) for r in c.execute(q)]

    def set_archived(self, eid: str, archived: bool = True) -> None:
        """Archive = out of the working set, but never deleted: the provenance record is WORM, so experiments are
        retired, not erased."""
        row = self.get(eid)
        if row is None:
            raise KeyError(eid)
        self.update(eid, row["status"], archived=archived)

    def delete_experiment(self, eid: str) -> bool:
        """Hard-remove an experiment row (registry only: the provenance ledger is WORM and keeps the audit trail)."""
        with self.db.write() as c:
            return c.execute(delete(experiments).where(experiments.c.id == eid)).rowcount > 0

    def purge_archived(self) -> int:
        """Hard-delete archived REGISTRY rows. Provenance (proef.db) is untouched."""
        with self.db.write() as c:
            n = c.execute(delete(experiments).where(experiments.c.payload.like(_ARCHIVED))).rowcount
            # drop program links whose experiment no longer exists
            c.execute(delete(program_experiments).where(
                program_experiments.c.experiment_id.not_in(select(experiments.c.id))))
            return n

    # -- programs ---------------------------------------------------------------------------------------------------
    def _next_program_seq(self, c: Connection) -> int:
        cur = c.execute(select(meta.c.value).where(meta.c.key == "program_seq")).scalar()
        n = int(cur) + 1 if cur else 1
        upsert(c, meta, {"key": "program_seq", "value": str(n)}, ["key"])
        return n

    def upsert_program(self, slug: str, name: str, doc: dict) -> None:
        now = time.time()
        with self.db.write() as c:
            prev = c.execute(select(programs.c.doc).where(programs.c.slug == slug)).scalar()
            if not doc.get("program_id"):
                if prev is None:
                    # every program gets a stable human id: PRG-001, PRG-002, …
                    doc = {**doc, "program_id": f"PRG-{self._next_program_seq(c):03d}"}
                elif json.loads(prev).get("program_id"):
                    doc = {**doc, "program_id": json.loads(prev)["program_id"]}
            upsert(c, programs, {"slug": slug, "name": name, "doc": json.dumps(doc), "created_at": now,
                                 "updated_at": now}, ["slug"], keep=["created_at"])

    def delete_program(self, slug: str) -> None:
        """Remove the program and its links; experiments survive unlinked, and their campaign specs only lose the
        program."""
        with self.db.write() as c:
            c.execute(delete(program_experiments).where(program_experiments.c.program_slug == slug))
            c.execute(update(campaign_specs).where(campaign_specs.c.program_slug == slug).values(program_slug=None))
            c.execute(delete(programs).where(programs.c.slug == slug))

    def get_program(self, slug: str) -> dict | None:
        with self.db.read() as c:
            raw = c.execute(select(programs.c.doc).where(programs.c.slug == slug)).scalar()
        return json.loads(raw) if raw else None

    def db_programs(self) -> list[dict]:
        with self.db.read() as c:
            rows = c.execute(select(programs.c.slug, programs.c.name, programs.c.doc, programs.c.updated_at)
                             .order_by(programs.c.created_at)).all()
        return [{"slug": r.slug, "name": r.name, "doc": json.loads(r.doc), "updated_at": r.updated_at} for r in rows]

    def db_program_count(self) -> int:
        with self.db.read() as c:
            return c.execute(select(func.count()).select_from(programs)).scalar_one()

    # -- the program-experiment relation -----------------------------------------------------------------------------
    def link_experiment(self, program_slug: str, eid: str, role: str = "leaf", campaign_root: str | None = None,
                        question: str = "", status: str = "executing") -> None:
        """Role 'campaign' marks a problem-tree ROOT (campaign container); role 'leaf' marks a single experiment under
        the program (campaign_root set when it belongs to a decomposed campaign)."""
        with self.db.write() as c:
            upsert(c, program_experiments,
                   {"program_slug": program_slug, "experiment_id": eid, "role": role, "campaign_root": campaign_root,
                    "question": (question or "")[:120], "status": status, "created_at": time.time()},
                   ["program_slug", "experiment_id"], keep=["created_at"])

    def program_links(self, slug: str) -> list[dict]:
        t = program_experiments
        with self.db.read() as c:
            rows = c.execute(select(t.c.program_slug, t.c.experiment_id, t.c.role, t.c.campaign_root, t.c.question,
                                    t.c.status).where(t.c.program_slug == slug).order_by(t.c.created_at)).all()
        return [{"program": r[0], "eid": r[1], "role": r[2], "campaign_root": r[3], "question": r[4], "status": r[5]}
                for r in rows]

    # -- campaign specs ---------------------------------------------------------------------------------------------
    def set_campaign_spec(self, eid: str, *, objective: str, program_slug: str | None = None,
                          constraints: list | None = None, success_metric: str | None = None, k: int | None = None,
                          rounds: int | None = None, autonomy: str | None = None, hypothesis_source: str | None = None,
                          n_candidates: int | None = None, modality: str | None = None) -> None:
        with self.db.write() as c:
            upsert(c, campaign_specs,
                   {"experiment_id": eid, "program_slug": program_slug, "objective": objective,
                    "constraints_json": json.dumps(constraints) if constraints else None,
                    "success_metric": success_metric, "k": k, "rounds": rounds, "autonomy": autonomy,
                    "hypothesis_source": hypothesis_source, "n_candidates": n_candidates, "modality": modality,
                    "created_at": time.time()}, ["experiment_id"])

    def get_campaign_spec(self, eid: str) -> dict | None:
        t = campaign_specs
        with self.db.read() as c:
            r = c.execute(select(t).where(t.c.experiment_id == eid)).first()
        if not r:
            return None
        return {"experiment_id": r.experiment_id, "program_slug": r.program_slug, "objective": r.objective,
                "constraints": json.loads(r.constraints_json) if r.constraints_json else [],
                "success_metric": r.success_metric, "k": r.k, "rounds": r.rounds, "autonomy": r.autonomy,
                "hypothesis_source": r.hypothesis_source, "n_candidates": r.n_candidates, "modality": r.modality}

    # -- wizard sessions (one JSON document per guided experiment) ---------------------------------------------------
    def create_wizard_session(self, sid: str, eid: str, step: int, doc: dict) -> None:
        now = time.time()
        with self.db.write() as c:
            c.execute(insert(wizard_sessions).values(id=sid, eid=eid, step=step, doc=json.dumps(doc),
                                                     created_at=now, updated_at=now))

    def get_wizard_session(self, sid: str) -> tuple[dict, int]:
        with self.db.read() as c:
            r = c.execute(select(wizard_sessions.c.step, wizard_sessions.c.doc)
                          .where(wizard_sessions.c.id == sid)).first()
        if not r:
            raise KeyError(f"wizard session {sid} not found")
        return json.loads(r.doc), r.step

    def save_wizard_session(self, sid: str, eid: str, step: int, doc: dict) -> None:
        with self.db.write() as c:
            c.execute(update(wizard_sessions).where(wizard_sessions.c.id == sid)
                      .values(eid=eid, step=step, doc=json.dumps(doc, default=str), updated_at=time.time()))

    # -- analysis sessions (one JSON document per analysis, with immutable revisions) --------------------------------
    def create_analysis_session(self, aid: str, profile: str, state: str, doc: dict) -> None:
        now = time.time()
        with self.db.write() as c:
            c.execute(insert(analysis_sessions).values(id=aid, profile=profile, state=state, revision=1,
                                                       doc=json.dumps(doc), created_at=now, updated_at=now))

    def get_analysis_session(self, aid: str) -> dict | None:
        t = analysis_sessions
        with self.db.read() as c:
            r = c.execute(select(t.c.profile, t.c.state, t.c.revision, t.c.doc).where(t.c.id == aid)).first()
        return None if r is None else {"profile": r.profile, "state": r.state, "revision": r.revision, "doc": r.doc}

    def list_analysis_sessions(self, limit: int = 50) -> list[dict]:
        t = analysis_sessions
        with self.db.read() as c:
            rows = c.execute(select(t.c.id, t.c.profile, t.c.state, t.c.revision, t.c.updated_at)
                             .order_by(t.c.updated_at.desc()).limit(limit)).all()
        return [{"id": r.id, "profile": r.profile, "state": r.state, "revision": r.revision, "updated_at": r.updated_at}
                for r in rows]

    def save_analysis_session(self, aid: str, state: str, revision: int, doc: dict) -> None:
        t = analysis_sessions
        with self.db.write() as c:
            c.execute(update(t).where(t.c.id == aid).values(state=state, revision=revision, doc=json.dumps(doc),
                                                            updated_at=time.time()))
