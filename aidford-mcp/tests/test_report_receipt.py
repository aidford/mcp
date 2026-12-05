"""Core receipt reconciliation for task-bound MCP reports."""
import json
from types import SimpleNamespace

import pytest

from aidford_mcp.canonical_tools import job_evidence, register
from test_canonical import fixture


def setup(tmp_path):
    a, t, c, _, _ = fixture(tmp_path)
    b = a.job_binding("demo", c["path"], c["version"], "chat-one")
    rows = {i: {"spec": json.dumps({"task_binding": b})}
            for i in ("job-one", "job-two")}
    states = {i: {"state": "succeeded", "exit_code": 0, "last_confirmed": 123}
              for i in rows}
    runtime = SimpleNamespace(row=rows.__getitem__, status=states.__getitem__)
    g = SimpleNamespace(authority=a, trusted=True,
                        session=SimpleNamespace(id="chat-one"),
                        workspace=lambda p: p, runtime=lambda p: runtime)
    return g, a, c, rows, states


def report(g, c, ids=("job-one",), key="report-one", submit=True):
    return job_evidence(g, "demo", c["path"], c["version"], None, list(ids), key, submit)


def test_submit_response_loss_reconciles_core_receipt(tmp_path):
    g, a, c, _, _ = setup(tmp_path)
    first = report(g, c)
    assert first["execution"] == "verification" and not first.get("lease")
    replay = report(g, c)
    assert replay == first
    assert len([e for e in replay["events"] if e["id"] == "report-one"]) == 1
    receipt = a.receipt("demo", c["path"], "report-one")
    assert receipt["task_id"] == c["id"]
    assert receipt["action"] == "submit" and receipt["actor"] == "chat-one"
    assert len(replay["result_versions"]) == 1


def test_checkpoint_retry_and_mismatched_receipt(tmp_path):
    g, a, c, _, _ = setup(tmp_path)
    first = report(g, c, submit=False)
    assert report(g, c, submit=False) == first
    with pytest.raises(ValueError, match="receipt"):
        report(g, c, ids=("job-two",), submit=False)
    with pytest.raises(ValueError, match="receipt"):
        report(g, c, submit=True)


def test_replay_cannot_cross_authority(tmp_path):
    g, a, c, rows, _ = setup(tmp_path)
    report(g, c)
    spec = json.loads(rows["job-one"]["spec"])
    spec["task_binding"]["authority_epoch"] = "foreign"
    rows["job-one"]["spec"] = json.dumps(spec)
    with pytest.raises(PermissionError, match="binding"):
        report(g, c)


def test_unknown_outcome_never_reported_as_checkpoint(tmp_path):
    g, a, c, _, states = setup(tmp_path)
    states["job-one"]["state"] = "unrecognized"
    with pytest.raises(ValueError, match="outcome"):
        report(g, c, submit=False)
    assert a.card("demo", c["path"])["version"] == c["version"]


def test_receipt_tool_is_read_only(tmp_path):
    from mcp.server.fastmcp import FastMCP
    g, a, c, _, _ = setup(tmp_path)
    first = report(g, c)
    mcp = FastMCP("fixture")
    register(mcp, g)
    tool = mcp._tool_manager.get_tool("aidford_card")
    receipt = tool.fn(project="demo", path=c["path"], operation="receipt",
                      command_id="report-one")
    assert receipt["task_id"] == c["id"] and receipt["action"] == "submit"
    assert a.card("demo", c["path"]) == first
    with pytest.raises(FileNotFoundError):
        tool.fn(project="demo", path=c["path"], operation="receipt",
                command_id="missing")
