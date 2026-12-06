"""Context budget must include metadata, jobs and omission markers."""
import json
from types import SimpleNamespace

import pytest

from aidford_core.contracts import SessionContract
from aidford_mcp.gateway import Gateway,Runtime
from test_gateway import make


def size(value):
    return len(json.dumps(value,ensure_ascii=False,default=str))


def test_context_budget_includes_identity_and_optional_runtime(tmp_path,monkeypatch):
    w=make(tmp_path,"Demo")
    g=Gateway(w,SessionContract(id="budget-worker",provider="claude",project="Demo",role="worker"),
              trusted_runtime=True)
    cards=[{"path":f"project/tasks/{i}.md","title":"Task "+str(i),"version":str(i),
            "properties":{"id":str(i),"status":"working"}} for i in range(80)]
    binding={"project":"Demo","source":"Core","space":"s","authority_epoch":"e","registry_id":"r","path":"project"}
    g.authority=SimpleNamespace(tasks=lambda p:cards,binding=lambda p:binding,
                                brief=lambda p:{"HANDOFF.md":"x"*10000},search=lambda *a:[])
    monkeypatch.setattr(Runtime,"recent",lambda self:[{"job_id":str(i),"detail":"x"*4000} for i in range(8)])
    result=g.context("Demo",budget=2000,chat_id="budget-label")
    assert size(result)<=2000
    assert result["memory_binding"]==binding
    assert result["session"]["provider"]=="claude"
    assert result["cards"] and result["cards_more"]
    assert result["cards_next_offset"]==len(result["cards"])
    assert "jobs" in result["omitted_sections"]
    assert "memory" in result["omitted_sections"]


def test_context_budget_fails_explicitly_if_mandatory_metadata_cannot_fit(tmp_path):
    w=make(tmp_path,"Demo")
    g=Gateway(w,SessionContract(id="budget-observer",provider="claude",project="Demo",role="observer"))
    g.authority=SimpleNamespace(tasks=lambda p:[],binding=lambda p:{"project":p,"path":"x"*3000},
                                brief=lambda p:{},search=lambda *a:[])
    with pytest.raises(ValueError,match="mandatory context"):
        g.context("Demo",budget=2000)
