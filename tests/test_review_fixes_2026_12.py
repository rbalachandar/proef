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
    for db in (WizardStore(tmp_path / "w.db").db, Flywheel(str(tmp_path / "f.db")).db):
        with db.read() as c:
            assert c.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert c.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 30_000
            assert c.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 0


def test_migrations_apply_once_in_order_and_a_failed_step_changes_nothing(tmp_path):
    from proef.db import Database
    db = Database(tmp_path / "m.db")
    seen = []
    steps = [lambda c: (seen.append(1), c.exec_driver_sql("CREATE TABLE a (x)")),
             lambda c: (seen.append(2), c.exec_driver_sql("ALTER TABLE a ADD COLUMN y"))]
    assert db.migrate(steps) == 2 and db.migrate(steps) == 2
    assert seen == [1, 2], "a second open applies nothing"

    def bad(c):
        c.exec_driver_sql("CREATE TABLE b (x)")
        raise RuntimeError("half done")
    with pytest.raises(RuntimeError):
        db.migrate([*steps, bad])
    with db.read() as c:
        assert c.exec_driver_sql("PRAGMA user_version").scalar_one() == 2
        assert not c.exec_driver_sql("SELECT name FROM sqlite_master WHERE name='b'").all(), "rolled back whole"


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
    with fw.db.read() as c:
        cols = {r[1] for r in c.exec_driver_sql("PRAGMA table_info(outcomes)")}
        assert {"threshold", "evidence_run"} <= cols
        assert [tuple(r) for r in c.exec_driver_sql("SELECT candidate FROM outcomes")] == [("C1",)]


def test_threads_writing_one_registry_never_hit_database_is_locked(tmp_path):
    import threading

    from proef.wizard_store import WizardStore
    path = tmp_path / "w.db"
    errors: list[BaseException] = []

    def work(n):
        try:
            ws = WizardStore(path)                     # each call checks a connection out of the pool, as request handlers do
            for i in range(25):
                ws.create(f"q{n}-{i}", "causal_modification", "t")
        except BaseException as exc:                   # noqa: BLE001 - the test reports any failure
            errors.append(exc)
    ts = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    with WizardStore(path).db.read() as c:
        assert c.exec_driver_sql("SELECT COUNT(*) FROM experiments").scalar_one() == 200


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


def test_concurrent_read_modify_write_of_one_payload_loses_nothing(tmp_path):
    """The campaign writes its problem id into the same JSON payload the API updates: neither edit may be lost."""
    import threading

    from proef.wizard_store import WizardStore
    ws = WizardStore(tmp_path / "w.db")
    eid = ws.create("q", "causal_modification", "t")
    errors: list[BaseException] = []

    def edit(prefix):
        try:
            mine = WizardStore(tmp_path / "w.db")
            for i in range(40):
                mine.update(eid, "designing", **{f"{prefix}{i}": i})
        except BaseException as exc:                   # noqa: BLE001 - the test reports any failure
            errors.append(exc)
    ts = [threading.Thread(target=edit, args=(p,)) for p in "abcd"]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    payload = ws.get(eid)["payload"]
    assert sum(1 for k in payload if k[0] in "abcd" and k[1:].isdigit()) == 160


def test_a_file_database_is_opened_once_and_reopened_if_the_file_is_removed(tmp_path):
    from proef.wizard_store import WizardStore
    path = tmp_path / "w.db"
    a, b = WizardStore(path), WizardStore(path)
    assert a.db is b.db, "each request must not build its own engine"
    a.create("q", "causal_modification", "t", eid="e1")
    a.db.close()
    path.unlink()
    for ext in ("-wal", "-shm"):
        (tmp_path / f"w.db{ext}").unlink(missing_ok=True)
    fresh = WizardStore(path)
    assert fresh.db is not a.db and fresh.get("e1") is None, "a removed file starts over, with its tables"


# ---- found by the type checker (ty): calls that would have crashed when reached

def test_specifying_a_design_records_the_stage_transition(tmp_path):
    """`specify_design` passed a keyword its helper does not take: it raised TypeError on every call."""
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    from proef.core.contracts import Actor, ActorKind
    from proef.core.hypothesis import ExperimentDesign, HypothesisTracker, ProblemStatement
    store = SqliteProvenanceStore(str(tmp_path / "p.db"))
    t = HypothesisTracker(store, Actor(kind=ActorKind.human, id="u"))
    problem = ProblemStatement(objective="find a binder", constraints=[])
    t.define_problem(problem, environment={})
    h = t.propose_portfolio(problem, [{"statement": "A binds", "candidate": "A", "assay_type": "binding",
                                       "predicted": "1 uM", "predicted_value": 1.0}])[0]
    t.specify_design(h, ExperimentDesign(assay_type="binding"))
    assert h.status == "designed"
    kinds = [r.decision.get("designed_for") for r in store.branch_records(h.branch_id) if r.decision]
    assert h.hypothesis_id in kinds


def test_a_device_that_returns_no_measurements_yields_a_valid_empty_result(monkeypatch):
    """The fallback built an AssayResult without its required `instrument`, so it raised instead of returning."""
    from proef.adapters.lab.mhs_driver import MhsDriverLab
    lab = MhsDriverLab(mhs_url="http://device.invalid", device_id="mhs-1")
    monkeypatch.setattr(lab, "_call", lambda *a, **k: {"status": "done"})
    res = lab.fetch_results("run-1")
    assert res.protocol_id == "run-1" and res.measurements == [] and res.instrument.instrument_id == "mhs-1"


def test_archiving_an_unknown_experiment_is_a_key_error_not_a_type_error(tmp_path):
    from proef.wizard_store import WizardStore
    with pytest.raises(KeyError):
        WizardStore(tmp_path / "w.db").set_archived("nope")


# ---- every URL Proef opens goes through proef.net

@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://host/x", "data:text/plain,hi", "http://", "//host/x", "javascript:1"])
def test_only_http_urls_with_a_host_are_opened(url):
    from proef.net import check_url, make_request, open_url
    for call in (lambda: check_url(url), lambda: make_request(url), lambda: open_url(url, timeout=1)):
        with pytest.raises(ValueError, match="refusing"):
            call()


def test_http_and_https_pass_the_check():
    from proef.net import check_url
    assert check_url("https://example.org/a") and check_url("http://192.168.0.5:31950/health")


def test_no_module_opens_a_url_by_itself():
    import pathlib
    src = pathlib.Path(__file__).parent.parent / "src" / "proef"
    offenders = [str(p.relative_to(src)) for p in src.rglob("*.py")
                 if p.name != "net.py" and "experiments" not in p.parts
                 and ("urllib.request.urlopen" in p.read_text() or "urllib.request.Request(" in p.read_text())]
    assert offenders == [], f"use proef.net.open_url / make_request: {offenders}"


def test_a_toxicophore_alert_that_cannot_be_evaluated_is_reported_not_hidden(monkeypatch):
    """A screen that silently skipped a rule looked as thorough as one that ran it."""
    pytest.importorskip("rdkit")
    from rdkit import Chem

    from proef.adapters.bio import tox_alerts
    real = Chem.MolFromSmarts
    first = tox_alerts.ALERTS[0][1]
    monkeypatch.setattr(Chem, "MolFromSmarts", lambda smarts, *a, **k: (_ for _ in ()).throw(ValueError("bad rule"))
                        if smarts == first else real(smarts, *a, **k))
    out = tox_alerts.screen_smiles("CCO")
    assert out["status"] == "checked" and out["skipped_alerts"] == [tox_alerts.ALERTS[0][0]]
    monkeypatch.undo()
    assert "skipped_alerts" not in tox_alerts.screen_smiles("CCO")


# ---- the eval suite registers itself by being imported. An unused-import cleanup removed that import and `proef eval`
# ---- reported "no tasks matched" until CI's eval job caught it. These run in a fresh interpreter, because any other
# ---- test that imports the suite would hide the bug.

def _fresh(code_or_args, module=False):
    import subprocess
    import sys
    cmd = [sys.executable, "-m", *code_or_args] if module else [sys.executable, "-c", code_or_args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def test_the_eval_command_finds_its_tasks_in_a_fresh_process():
    r = _fresh(["proef.cli", "eval", "--task", "reviewer-integrity"], module=True)
    assert r.returncode == 0 and "no tasks matched" not in r.stdout + r.stderr, r.stdout + r.stderr


def test_the_leaderboard_labels_tasks_by_suite_in_a_fresh_process(tmp_path):
    import json
    import os
    import subprocess
    import sys
    (tmp_path / "results.json").write_text(json.dumps([{
        "task": "model-esol", "score": 1.0, "passed": True, "notes": "", "metrics": {}}]))
    (tmp_path / "leaderboard.md").write_text("# board\n")
    code = ("from proef.evals import harness\n"
            "p = harness.leaderboard_payload()\n"
            "print(sorted({str(t.get('suite')) for t in p['tasks']}))")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PROEF_EVALS_DIR": str(tmp_path)})
    assert "models" in r.stdout and "epistemics" not in r.stdout, r.stdout + r.stderr   # "epistemics" is the DEFAULT for an unknown task


def test_make_gate_rejects_a_backend_that_cannot_plan_routes():
    """`synthesis_backend="simulated"` used to die with an AttributeError deep in the campaign; it now says why."""
    from proef.adapters.retrosynthesis import get_retrosynthesis_adapter
    assert not hasattr(get_retrosynthesis_adapter("simulated"), "plan_routes")
    import inspect

    import proef.campaign.execution as ex
    assert "cannot plan routes for the Make gate" in inspect.getsource(ex)
