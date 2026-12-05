"""Resume a canonical task without the old chat or a local run checkpoint."""
import time
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp import FastMCP

from aidford_core.memory import Conflict
from aidford_mcp.canonical_tools import register
from aidford_mcp.gateway import Runtime
from test_canonical import fixture


def setup(tmp_path, monkeypatch):
    a, t, c, _, _ = fixture(tmp_path)
    who = "chat-one"
    def command(action, data, key, role="bot"):
        nonlocal c
        c = t.command(c["space"], c["path"], c["version"], action,
                      data, role, key, who if role == "bot" else None)
    command("ask", {"question": "Which scope?"}, "question-one")
    command("answer", {"answer": "MCP only"}, "answer-one", "human")
    command("claim", {"ttl": 300}, "claim-after-answer")
    command("checkpoint", {"text": "RED reproduced"}, "checkpoint-one")
    data = tmp_path / "runtime"
    data.mkdir()
    rt = Runtime(SimpleNamespace(repo=tmp_path/"repo", data=data))
    monkeypatch.setattr(rt, "launch", lambda *a: None)
    binding = a.job_binding("demo", c["path"], c["version"], who)
    def job(id, b, state, heartbeat=None, exit_code=None):
        rt.start(id, ["sensitive fixture command"], "python", 10,
                 actor=who, task_binding=b)
        with rt.connect() as db:
            db.execute("UPDATE jobs SET state=?,heartbeat=?,exit_code=? WHERE id=?",
                       (state, heartbeat or time.time(), exit_code, id))
        (rt.root/(id+".log")).write_text("sensitive fixture output")
    job("old-job-01", {**binding, "lease_id": "prior-lease"}, "succeeded", exit_code=0)
    job("live-job-01", binding, "running", time.time()-90)
    job("other-job-01", {**binding, "card_id": "other"}, "succeeded", exit_code=0)
    job("epoch-job-01", {**binding, "authority_epoch": "old"}, "succeeded", exit_code=0)
    job("unbound-job", None, "queued")
    g = SimpleNamespace(authority=a, trusted=True,
                        session=SimpleNamespace(id="fresh-model",provider="claude"),
                        workspace=lambda p: p, runtime=lambda p: rt)
    return g, a, t, c, rt


def resume(g, card, **args):
    mcp = FastMCP("fixture")
    register(mcp, g)
    return mcp._tool_manager.get_tool("aidford_card").fn(
        project="demo", path=card["path"], operation="resume", **args)


def test_resume_from_fresh_model_without_run_id(tmp_path, monkeypatch):
    g, a, t, c, rt = setup(tmp_path, monkeypatch)
    first = resume(g, c)
    assert first["card"] == c
    assert first["card"]["decisions"][-1]["answer"] == "MCP only"
    assert first["card"]["checkpoints"][-1] == "RED reproduced"
    assert first["readiness"]["version"] == c["version"]
    assert first["readiness"]["claimable"] is False
    assert first["last_command_id"] == "checkpoint-one"
    jobs = first["runtime_jobs"]
    assert jobs["source"] == "local_runtime"
    assert {j["job_id"] for j in jobs["jobs"]} == {"old-job-01", "live-job-01"}
    assert {j["job_id"]: j["state"] for j in jobs["jobs"]}["live-job-01"] == "unknown"
    assert {j["job_id"]: j["current_lease"] for j in jobs["jobs"]} == {
        "old-job-01": False, "live-job-01": True}
    assert "sensitive fixture" not in str(first)
    assert a.card("demo", c["path"]) == c
    assert resume(g,c)["card"]["lease"]["actor"] == "chat-one"


def test_resume_paged_jobs_and_observer_no_runtime(tmp_path, monkeypatch):
    g, a, t, c, rt = setup(tmp_path, monkeypatch)
    first = resume(g, c, limit=1)["runtime_jobs"]
    assert first["more"] and first["next_offset"] == 1
    second = resume(g, c, offset=first["next_offset"], limit=1)["runtime_jobs"]
    assert not second["more"] and len(second["jobs"]) == 1
    assert first["jobs"][0]["job_id"] != second["jobs"][0]["job_id"]
    g.trusted = False
    g.runtime = lambda *a: pytest.fail("observer must not inspect local runtime")
    result = resume(g,c)
    assert result["runtime_jobs"] is None
    assert result["card"] == c


def test_resume_fails_closed_on_inconsistent_core_version(tmp_path, monkeypatch):
    g, a, t, c, rt = setup(tmp_path, monkeypatch)
    original = a.tracker
    def tracker(project, actor=None):
        obj = original(project, actor)
        real = obj.readiness
        obj.readiness = lambda *args: {**real(*args), "version": "newer"}
        return obj
    monkeypatch.setattr(a, "tracker", tracker)
    with pytest.raises(Conflict):
        resume(g,c)
