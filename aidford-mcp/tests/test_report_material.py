"""Report recovery material in the same canonical FSM transition."""
import json

import pytest
from mcp.server.fastmcp import FastMCP

from aidford_mcp.canonical_tools import register
from test_report_receipt import setup


def report(g,c,**kw):
    mcp=FastMCP("fixture")
    register(mcp,g)
    return mcp._tool_manager.get_tool("aidford_report_task").fn(
        project="demo",path=c["path"],version=c["version"],
        job_ids=["job-one"],command_id="rich-report",**kw)


def test_report_persists_recovery_material_and_observed_evidence(tmp_path):
    g,a,c,_,_=setup(tmp_path)
    args=dict(summary="Parser corrected",next_steps=["Independent review"],
              references=["commit:abc123","tests:parser"],submit=True)
    first=report(g,c,**args)
    result=json.loads(first["result"])
    assert result["kind"]=="mcp-job-evidence"
    assert result["summary"]=="Parser corrected"
    assert result["next_steps"]==["Independent review"]
    assert result["reported_references"]==["commit:abc123","tests:parser"]
    assert result["jobs"][0]["exit_code"]==0
    assert first["execution"]=="verification"
    assert report(g,c,**args)==first
    with pytest.raises(ValueError,match="receipt"):
        report(g,c,**{**args,"summary":"Different result"})
    assert a.card("demo",c["path"])==first


def test_checkpoint_keeps_failure_and_next_action(tmp_path):
    g,a,c,_,states=setup(tmp_path)
    states["job-one"].update(state="failed",exit_code=1)
    first=report(g,c,summary="RED confirmed",next_steps=["Fix parser"],submit=False)
    result=json.loads(first["checkpoints"][-1])
    assert result["summary"]=="RED confirmed"
    assert result["jobs"][0]["state"]=="failed"
    assert first["execution"]=="running"
    assert report(g,c,summary="RED confirmed",next_steps=["Fix parser"],submit=False)==first


@pytest.mark.parametrize("args",[
    {"summary":" "},
    {"summary":"x"*4001},
    {"next_steps":[""]},
    {"references":["x"*501]},
    {"next_steps":["x"]*21},
])
def test_invalid_report_material_has_no_side_effect(tmp_path,args):
    g,a,c,_,_=setup(tmp_path)
    with pytest.raises(ValueError,match="report"):
        report(g,c,**args)
    assert a.card("demo",c["path"])==c
