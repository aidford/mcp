"""Discover executable tasks using Core readiness, not board columns."""
from types import SimpleNamespace

import pytest

from aidford_core.memory import Conflict
from aidford_mcp.gateway import Gateway
from aidford_mcp.cli import server
from test_canonical import fixture
from test_gateway import make
from aidford_core.contracts import SessionContract


def setup(tmp_path):
    a, t, c, _, _ = fixture(tmp_path)
    base = a.binding("demo")
    dep = t.create(c["space"], base["path"], "Prerequisite", mode="manual")
    pending = t.create(c["space"], base["path"], "Blocked draft", mode="bot")
    pending = t.command(pending["space"], pending["path"], pending["version"],
                        "link_add", {"kind": "depends_on", "path": dep["path"]},
                        "human", "link-dep")
    draft = t.create(c["space"], base["path"], "Unapproved draft", mode="bot")
    ready = t.create(c["space"], base["path"], "Ready shaping", mode="bot")
    ready = t.command(ready["space"], ready["path"], ready["version"],
                      "start", {}, "human", "start-ready")
    g = object.__new__(Gateway)
    g.default = "demo"
    g.workspaces = {"demo": SimpleNamespace(project="demo")}
    g.authority = a
    return g, a, t, c, dep, pending, draft, ready


def test_core_readiness_distinguishes_draft_blocked_leased_and_claimable(tmp_path):
    g, a, t, c, dep, pending, draft, ready = setup(tmp_path)
    page = g.cards("demo", limit=20, include_readiness=True)
    rows = {r["path"]: r for r in page["cards"]}
    assert page["total_cards"] == 5
    assert rows[c["path"]]["readiness"]["claimable"] is False
    assert rows[pending["path"]]["readiness"]["dependencies_ready"] is False
    assert rows[draft["path"]]["readiness"]["claimable"] is False
    assert rows[ready["path"]]["readiness"]["claimable"] is True
    for path, row in rows.items():
        assert row["readiness"]["version"] == row["version"]
        assert a.card("demo", path)["version"] == row["version"]
    assert "readiness" not in g.cards("demo")["cards"][0]


def test_readiness_is_page_bounded_and_never_reorders(tmp_path, monkeypatch):
    g, a, t, c, dep, pending, draft, ready = setup(tmp_path)
    ordinary = g.cards("demo", offset=1, limit=2)
    calls = []
    original = a.tracker
    def tracker(project, actor=None):
        obj = original(project, actor)
        real = obj.readiness
        def check(space, path):
            calls.append(path)
            return real(space, path)
        obj.readiness = check
        return obj
    monkeypatch.setattr(a, "tracker", tracker)
    page = g.cards("demo", offset=1, limit=2, include_readiness=True)
    paths = [r["path"] for r in ordinary["cards"]]
    assert calls == paths == [r["path"] for r in page["cards"]]
    assert page["next_offset"] == ordinary["next_offset"]
    with pytest.raises(ValueError, match="readiness"):
        g.cards("demo", limit=21, include_readiness=True)
    g.authority = None
    with pytest.raises(PermissionError, match="canonical"):
        g.cards("demo", limit=2, include_readiness=True)


def test_stale_readiness_does_not_advertise_claimability(tmp_path, monkeypatch):
    g, a, t, c, dep, pending, draft, ready = setup(tmp_path)
    original = a.tracker
    def tracker(project, actor=None):
        obj = original(project, actor)
        real = obj.readiness
        obj.readiness = lambda *args: {**real(*args), "version": "changed"}
        return obj
    monkeypatch.setattr(a, "tracker", tracker)
    with pytest.raises(Conflict):
        g.cards("demo", limit=2, include_readiness=True)


def test_registered_cards_tool_exposes_optional_readiness(tmp_path, monkeypatch):
    w = make(tmp_path, "Demo")
    s = SessionContract(id="observer-one", provider="claude", project="Demo", role="observer")
    authority = SimpleNamespace(
        tasks=lambda project: [{"path":"p", "title":"T", "version":"v",
                                "properties":{"id":"i","status":"queued"}}],
        readiness=lambda project,path,version,card_id: {
            "id":"i","version":"v","claimable":False,
            "dependencies_ready":True,"verifiable":False})
    monkeypatch.setattr("aidford_mcp.canonical.from_gateway", lambda *args: authority)
    tool = server(w,s)._tool_manager.get_tool("aidford_cards")
    page = tool.fn(project="Demo", limit=1, include_readiness=True)
    assert page["cards"][0]["readiness"]["claimable"] is False
