"""S-T3 seam: Sandbox.exec contract — local execution, provenance,
isolation, docker hardening args, honest degradation."""
import sys

import pytest

from proef.adapters.sandbox.agentenv import AgentEnvSandbox
from proef.adapters.sandbox.docker import DockerSandbox
from proef.adapters.sandbox.local import LocalSandbox
from proef.adapters.store.sqlite import SqliteProvenanceStore
from proef.core.interfaces import system_actor


@pytest.fixture()
def sa():
    store = SqliteProvenanceStore(":memory:")
    return store, system_actor("t")


_SKIP_WIN = pytest.mark.skipif(sys.platform == "win32", reason="LocalSandbox requires a POSIX shell (sh)")


@_SKIP_WIN
def test_local_exec_runs_and_records(sa):
    store, actor = sa
    sb = LocalSandbox(branch_id="root", store=store, actor=actor)
    out = sb.exec("echo hi && pwd")
    assert out.startswith("hi") and "/work" in out
    ev = [r for r in store.branch_records("root")
          if r.event_type.value == "sandbox_exec"]
    assert len(ev) == 1
    d = ev[0].decision
    assert d["exit_code"] == 0 and len(d["command_sha256"]) == 16
    sb.destroy()


@_SKIP_WIN
def test_local_exec_isolation_between_sandboxes(sa):
    store, actor = sa
    a = LocalSandbox(branch_id="a", store=store, actor=actor)
    b = LocalSandbox(branch_id="b", store=store, actor=actor)
    a.exec("echo secret > token.txt")
    assert b.exec("ls") == ""           # b cannot see a's files
    with pytest.raises(RuntimeError):
        b.exec("cat token.txt")
    a.destroy()
    b.destroy()


@_SKIP_WIN
def test_local_fork_inherits_files_then_diverges(sa):
    store, actor = sa
    parent = LocalSandbox(branch_id="p", store=store, actor=actor)
    parent.exec("echo base > shared.txt")
    child = parent.fork()
    assert "base" in child.exec("cat shared.txt")
    child.exec("echo mine > only_child.txt")
    assert parent.exec("ls") == "shared.txt"   # writes never flow back
    parent.destroy()
    child.destroy()


@_SKIP_WIN
def test_local_exec_timeout_raises_and_records(sa):
    store, actor = sa
    sb = LocalSandbox(branch_id="to", store=store, actor=actor)
    with pytest.raises(TimeoutError):
        sb.exec("sleep 5", timeout=0.3)
    ev = [r.decision for r in store.branch_records("to")
          if r.event_type.value == "sandbox_exec"]
    assert ev and ev[-1]["timed_out"] is True
    sb.destroy()


def test_docker_create_args_are_hardened():
    calls = []

    class FakeRunner:
        binary = "docker"

        def run(self, *args, input=None):
            calls.append(list(args))
            return "cont-9"

        def run_capped(self, timeout, *args, input=None):
            calls.append(["CAPPED", timeout] + list(args))
            return (0, "out", False)

        def ok(self, *args):
            return True

    store = SqliteProvenanceStore(":memory:")
    actor = system_actor("t")
    sb = DockerSandbox(branch_id="d", store=store, actor=actor,
                       runner=FakeRunner())
    create = calls[0]
    for flag in ("--network", "none", "--memory", "--cpus", "--pids-limit",
                 "--cap-drop", "ALL", "--security-opt", "no-new-privileges"):
        assert flag in create, f"missing {flag}"
    assert [r.event_type.value for r in store.branch_records("d")][0] \
        == "sandbox_create"
    sb.exec("echo hi", timeout=5)
    exec_call = [c for c in calls if c and c[0] == "CAPPED"][-1]
    assert exec_call[1] == 13 and "exec" in exec_call      # 5 + grace
    assert "timeout" in exec_call and "--kill-after=2" in exec_call
    ev = [r.decision for r in store.branch_records("d")
          if r.event_type.value == "sandbox_exec"]
    assert ev and ev[0]["output_chars"] == 3 and ev[0]["exit_code"] == 0


def test_agentenv_exec_refuses_loudly():
    class DeadClient:
        def create(self, template_id, metadata=None):
            return {"sandboxID": "x1"}

    sb = AgentEnvSandbox(client=DeadClient(), branch_id="ae")
    with pytest.raises(NotImplementedError):
        sb.exec("echo hi")
