"""Regression tests for a provider-neutral, canonical recovery context."""
import pytest
from types import SimpleNamespace

from aidford_core.contracts import SessionContract
from aidford_mcp.gateway import Gateway
from aidford_mcp.cli import server
from test_gateway import make
from test_canonical import fixture


def test_registered_search_never_reads_local_replica(tmp_path, monkeypatch):
    w = make(tmp_path, "Demo")
    session = SessionContract(id="observer-one", provider="local-mcp", project="Demo", role="observer")
    canonical = [{"path": "Core/Canonical.md", "excerpt": "needle"}]
    calls = []

    def canonical_search(project, query, limit):
        calls.append((project, query, limit))
        return canonical

    def forbidden(*args, **kwargs):
        pytest.fail("local replica was queried in canonical mode")

    monkeypatch.setattr(type(w.memory), "search", forbidden)
    authority = SimpleNamespace(search=canonical_search, binding=lambda p: {"project": p})
    monkeypatch.setattr("aidford_mcp.canonical.from_gateway", lambda *args: authority)
    mcp = server(w, session)
    tool = mcp._tool_manager.get_tool("aidford_search")
    result = tool.fn(query="needle", project="Demo", limit=7)
    assert result["notes"] == canonical
    assert calls == [("Demo", "needle", 7)]
    assert result["memory_binding"] == {"project": "Demo"}


def test_canonical_search_fails_closed(tmp_path, monkeypatch):
    w = make(tmp_path, "Demo")
    session = SessionContract(id="observer-one", provider="local-mcp", project="Demo", role="observer")

    def denied(*args):
        raise PermissionError("canonical permission revoked")

    authority = SimpleNamespace(search=denied, binding=lambda p: {"project": p})
    monkeypatch.setattr("aidford_mcp.canonical.from_gateway", lambda *args: authority)
    mcp = server(w, session)
    tool = mcp._tool_manager.get_tool("aidford_search")
    with pytest.raises(PermissionError, match="revoked"):
        tool.fn(query="needle", project="Demo")


def test_tracking_session_preserves_provider(tmp_path):
    w = make(tmp_path, "Demo")
    s = SessionContract(id="claude-one", provider="claude", project="Demo", role="observer")
    g = Gateway(w, s)
    assert g.register_chat("Demo", "tracking-label").provider == s.provider
    assert g.session.id == "claude-one"


def test_decisions_are_in_canonical_brief(tmp_path):
    a, t, c, policy, cfg = fixture(tmp_path)
    leaf = "\u0420\u0435\u0448\u0435\u043d\u0438\u044f.md"
    path = a.binding("demo")["path"] + "/" + leaf
    a.write("demo", path, "Owner decision: no second FSM", "create")
    assert a.brief("demo")[leaf] == "Owner decision: no second FSM"
