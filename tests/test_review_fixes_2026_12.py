"""Regression guards from the December 2026 code review: the event loop is never blocked by a route,
uploads are bounded, and a campaign is registered before its process starts."""
from __future__ import annotations

import inspect
import uuid

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from proef.api.app import app


def test_no_route_handler_blocks_the_event_loop():
    """A plain `def` handler runs in a threadpool; an `async def` one that does synchronous work stalls every request."""
    allowed: set[str] = set()      # add a route here only with a reason: it must `await` everything it does
    bad = [r.path for r in app.routes if isinstance(r, APIRoute)
           and inspect.iscoroutinefunction(r.endpoint) and r.path not in allowed]
    assert bad == []


def test_an_oversized_upload_is_refused_without_reading_it_all(monkeypatch):
    monkeypatch.setattr("proef.api.v1.deps.MAX_UPLOAD_BYTES", 1024)
    r = TestClient(app).post("/api/v1/analyses", files={"file": ("plate.csv", b"a,b\n" * 2000)})
    assert r.status_code == 413 and r.json()["detail"]["type"] == "upload-too-large"


@pytest.fixture()
def spawned(monkeypatch):
    calls = []

    class FakeProc:
        pid = 4242
    monkeypatch.setattr("proef.api.launch.subprocess.Popen", lambda *a, **k: calls.append(a) or FakeProc())
    return calls


def _doc():
    return {"program": "Launch Order", "objective": "find a binder", "candidates": "A-1,A-2",
            "metric": "ic50_um", "direction": "min", "gate_value": 20, "unit": "uM", "custom": True}


def test_a_launch_registers_the_campaign_before_it_starts_the_process(spawned):
    from proef.api.launch import spawn_campaign
    from proef.wizard_store import WizardStore
    cid = spawn_campaign(_doc(), "Launch Order")
    row = WizardStore().get(cid)
    assert spawned and row["payload"]["agent"]["pid"] == 4242
    assert WizardStore().get_campaign_spec(cid)["program_slug"] == "launch-order"
    assert any(l["eid"] == cid for l in WizardStore().program_links("launch-order"))


def test_a_failed_registry_write_starts_no_process_and_leaves_no_row(spawned, monkeypatch):
    from proef.api import launch
    from proef.wizard_store import WizardStore

    def boom(*a, **k):
        raise RuntimeError("registry unavailable")
    monkeypatch.setattr("proef.program.link_leaf", boom)
    before = {e["id"] for e in WizardStore().ongoing()}
    with pytest.raises(RuntimeError):
        launch.spawn_campaign(_doc(), "Launch Order")
    assert spawned == [], "no process may start for a campaign nobody owns"
    assert {e["id"] for e in WizardStore().ongoing()} == before, "and no half-registered row is left behind"


def test_a_process_that_cannot_start_leaves_no_row(monkeypatch):
    from proef.api import launch
    from proef.wizard_store import WizardStore

    def nope(*a, **k):
        raise OSError("exec failed")
    monkeypatch.setattr("proef.api.launch.subprocess.Popen", nope)
    before = {e["id"] for e in WizardStore().ongoing()}
    with pytest.raises(OSError):
        launch.spawn_campaign(_doc(), f"Launch Order {uuid.uuid4().hex[:4]}")
    assert {e["id"] for e in WizardStore().ongoing()} == before


# ---- the API guard: nothing here was tested before

def _call(method, path, host="localhost", **kw):
    headers = {"host": host, **kw.pop("headers", {})}
    return getattr(TestClient(app), method)(path, headers=headers, **kw)


def test_a_non_local_host_is_refused_by_default(monkeypatch):
    monkeypatch.delenv("PROEF_ALLOW_REMOTE", raising=False)
    assert _call("get", "/api/system/health", host="lab.example.com").status_code == 403
    assert _call("get", "/api/system/health").status_code == 200


def test_remote_access_without_a_token_is_never_open(monkeypatch):
    monkeypatch.setenv("PROEF_ALLOW_REMOTE", "1")
    monkeypatch.delenv("PROEF_API_TOKEN", raising=False)
    monkeypatch.delenv("PROEF_API_TOKENS", raising=False)
    r = _call("get", "/api/system/health", host="lab.example.com")
    assert r.status_code == 403 and "requires PROEF_API_TOKEN" in r.json()["detail"]


def test_a_remote_client_needs_the_token_to_read_and_to_write(monkeypatch):
    monkeypatch.setenv("PROEF_ALLOW_REMOTE", "1")
    monkeypatch.setenv("PROEF_API_TOKENS", "alice:s3cret")
    assert _call("get", "/api/system/health", host="lab.example.com").status_code == 401
    ok = _call("get", "/api/system/health", host="lab.example.com", headers={"x-proef-token": "s3cret"})
    assert ok.status_code == 200
    bad = _call("get", "/api/system/health", host="lab.example.com", headers={"x-proef-token": "nope"})
    assert bad.status_code == 401


def test_local_writes_need_the_token_once_one_is_configured_and_refuse_foreign_origins(monkeypatch):
    monkeypatch.delenv("PROEF_ALLOW_REMOTE", raising=False)
    monkeypatch.setenv("PROEF_API_TOKEN", "tok")
    assert _call("post", "/api/v1/halt", json={"halted": False}).status_code == 401
    assert _call("post", "/api/v1/halt", json={"halted": False}, headers={"x-proef-token": "tok"}).status_code == 200
    foreign = _call("post", "/api/v1/halt", json={"halted": False},
                    headers={"x-proef-token": "tok", "origin": "https://evil.example"})
    assert foreign.status_code == 403


# ---- SQLite: one way to open a file, versioned migrations, reads never see an unfinished write

def test_every_store_opens_its_file_with_wal_and_a_long_busy_timeout(tmp_path):
    from proef.flywheel import Flywheel
    from proef.wizard_store import WizardStore
    for conn in (WizardStore(tmp_path / "w.db")._conn, Flywheel(str(tmp_path / "f.db"))._conn):
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000


def test_migrations_apply_once_in_order_and_a_failed_step_changes_nothing(tmp_path):
    from proef.sqlite_util import connect, migrate
    conn = connect(str(tmp_path / "m.db"))
    seen = []
    steps = [lambda c: (seen.append(1), c.execute("CREATE TABLE a (x)")),
             lambda c: (seen.append(2), c.execute("ALTER TABLE a ADD COLUMN y"))]
    assert migrate(conn, steps) == 2 and migrate(conn, steps) == 2
    assert seen == [1, 2], "a second open applies nothing"

    def bad(c):
        c.execute("CREATE TABLE b (x)")
        raise RuntimeError("half done")
    with pytest.raises(RuntimeError):
        migrate(conn, [*steps, bad])
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name='b'").fetchall(), "rolled back whole"


def test_a_flywheel_made_before_its_later_columns_is_upgraded_not_lost(tmp_path):
    import sqlite3

    from proef.flywheel import Flywheel
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE outcomes (ts REAL NOT NULL, problem_id TEXT, candidate TEXT NOT NULL, family TEXT,
                   assay TEXT, outcome TEXT NOT NULL, observed REAL, ci_low REAL, ci_high REAL)""")
    old.execute("INSERT INTO outcomes VALUES (1.0,'p','C1','fam','a','refuted',9.0,8.0,10.0)")
    old.commit()
    old.close()
    fw = Flywheel(path)
    cols = {r[1] for r in fw._conn.execute("PRAGMA table_info(outcomes)")}
    assert {"threshold", "evidence_run"} <= cols
    assert fw._conn.execute("SELECT candidate FROM outcomes").fetchall() == [("C1",)]


def test_threads_writing_one_registry_never_hit_database_is_locked(tmp_path):
    import threading

    from proef.wizard_store import WizardStore
    path = tmp_path / "w.db"
    errors: list[BaseException] = []

    def work(n):
        try:
            ws = WizardStore(path)                     # one connection per thread, like the API's request handlers
            for i in range(25):
                ws.create(f"q{n}-{i}", "causal_modification", "t")
        except BaseException as exc:                   # noqa: BLE001 - the test reports any failure
            errors.append(exc)
    ts = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    assert WizardStore(path)._conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 200


def test_a_reader_never_sees_a_write_that_is_not_committed(tmp_path):
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    from proef.core.contracts import Actor, ActorKind, Envelope, EventType
    from proef.core.interfaces import record_for
    st = SqliteProvenanceStore(str(tmp_path / "p.db"))
    st.append(record_for(Envelope(experiment_branch_id="b/1"), EventType.gate_decision,
                         Actor(kind=ActorKind.human, id="u"), decision={"kind": "x"}))
    st._conn.execute("BEGIN IMMEDIATE")               # another thread's write, half done
    st._conn.execute("INSERT INTO provenance VALUES ('r2','b/2',NULL,1.0,'h','{}')")
    assert st.branches() == ["b/1"], "an uncommitted branch must not be visible"
    st._conn.rollback()
    assert st.branches() == ["b/1"]
