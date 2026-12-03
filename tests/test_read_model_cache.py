"""The workbench polls every campaign several times a minute per open tab. Reading a campaign means parsing its whole
ledger branch, so the read-model is cached against a cheap change token, and the ledger has an index on the branch."""
from __future__ import annotations

import pytest

from tests.test_api_v1 import client, seeded  # noqa: F401  (fixtures)


def test_the_ledger_is_indexed_by_branch_and_artifact(tmp_path):
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    st = SqliteProvenanceStore(str(tmp_path / "p.db"))
    plan = " ".join(r[3] for r in st._conn.execute(
        "EXPLAIN QUERY PLAN SELECT payload FROM provenance WHERE branch_id=? ORDER BY rowid", ("b",)))
    assert "idx_provenance_branch" in plan, plan
    plan = " ".join(r[3] for r in st._conn.execute(
        "EXPLAIN QUERY PLAN SELECT payload FROM provenance WHERE artifact_id=?", ("a",)))
    assert "idx_provenance_artifact" in plan, plan


def test_branch_version_moves_only_when_that_branch_gets_a_record(tmp_path):
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    from proef.core.contracts import Actor, ActorKind, Envelope, EventType
    from proef.core.interfaces import record_for
    st = SqliteProvenanceStore(str(tmp_path / "p.db"))

    def add(branch):
        st.append(record_for(Envelope(experiment_branch_id=branch), EventType.gate_decision,
                             Actor(kind=ActorKind.human, id="u"), decision={"kind": "x"}))
    assert st.branch_version("a") == 0
    add("a")
    v1 = st.branch_version("a")
    add("b")
    assert st.branch_version("a") == v1, "another branch's record must not look like a change"
    add("a")
    assert st.branch_version("a") > v1


@pytest.fixture()
def counted(client, monkeypatch):  # noqa: F811     # `client` points the ledger at the seeded campaign's database
    """Count how often a campaign's ledger is actually read and parsed."""
    from proef.api.v1.services import programs as P
    P._digests.clear()
    calls = []
    real = P.load_campaign
    monkeypatch.setattr(P, "load_campaign", lambda eid: calls.append(eid) or real(eid))
    return P, calls


def test_an_unchanged_campaign_is_read_once(counted, seeded):  # noqa: F811
    P, calls = counted
    first, _ = P.campaign_digest(seeded["eid"])
    second, _ = P.campaign_digest(seeded["eid"])
    assert len(calls) == 1 and first == second


def test_a_new_ledger_record_makes_the_next_read_fresh(counted, seeded):  # noqa: F811
    from proef.adapters.store.sqlite import get_store
    from proef.core.contracts import Actor, ActorKind, Envelope, EventType
    from proef.core.interfaces import record_for
    P, calls = counted
    P.campaign_digest(seeded["eid"])
    branch = f"problem/{seeded['report'].problem_id}"
    get_store(seeded["db"]).append(record_for(
        Envelope(experiment_branch_id=branch), EventType.gate_decision, Actor(kind=ActorKind.human, id="u"),
        decision={"kind": "note"}))
    P.campaign_digest(seeded["eid"])
    assert len(calls) == 2


def test_a_cached_read_expires_so_unseen_changes_heal(counted, seeded, monkeypatch):  # noqa: F811
    P, calls = counted
    P.campaign_digest(seeded["eid"])
    monkeypatch.setattr(P, "_DIGEST_TTL", 0.0)
    P.campaign_digest(seeded["eid"])
    assert len(calls) == 2


def test_callers_get_their_own_copy_of_a_cached_digest(counted, seeded):  # noqa: F811
    P, _ = counted
    a, ha = P.campaign_digest(seeded["eid"])
    a.title = "mutated"
    a.funnel.claimed += 99
    ha.clear()
    b, hb = P.campaign_digest(seeded["eid"])
    assert b.title != "mutated" and b.funnel.claimed < 99 and hb, "a caller's edits must not leak into the cache"


def test_a_program_counts_its_runs_from_the_cached_read(counted, seeded):  # noqa: F811
    from proef import program as program_cfg
    P, calls = counted
    program_cfg.save_program_record(
        {"program": "Cache Prog", "custom": True, "objective": "x", "modality": "small molecule", "metric": "ic50_um",
         "direction": "min", "gate_value": 20, "unit": "µM", "mode": "autonomous"})
    program_cfg.link_leaf("Cache Prog", seeded["eid"], campaign_root="x", question="q")
    P.campaign_digest(seeded["eid"])
    n = len(calls)
    from proef.api.v1.schemas import Limits
    used = P.runs_committed("cache-prog", Limits())
    assert used == P.campaign_digest(seeded["eid"])[0].runs_used > 0
    assert len(calls) == n, "budget accounting reuses the cached read instead of parsing the ledger again"
