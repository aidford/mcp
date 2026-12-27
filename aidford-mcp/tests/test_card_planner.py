import json
from types import SimpleNamespace
import pytest
pytest.importorskip("aidford_core", reason="owner and remote modes need the private Core package")
from aidford_mcp.canonical import Authority
from aidford_mcp.canonical_tools import register

def test_planner_requires_explicit_profile_and_scope(tmp_path,monkeypatch):
    import aidford_core.remote as sdk
    cfg=tmp_path/"planner.json";cfg.write_text(json.dumps({"endpoint":"https://fixture.invalid","credential":"fixture-credential"}))
    a=object.__new__(Authority)
    a.remote=True;a.endpoint="https://fixture.invalid"
    a.policy={"work_profiles":{"reader":"reader","actors":{}},"server_authority":{"registry_id":"r","authority_epoch":"e"}}
    a.check=lambda project:{"space":"s","path":"project"} if project=="A" else (_ for _ in ()).throw(PermissionError("scope"))
    a.ref=lambda project,path:SimpleNamespace(space_id="s",path=path) if path.startswith("project/") else (_ for _ in ()).throw(PermissionError("scope"))
    with pytest.raises(PermissionError):a.planning_call("A","create","new",data={"title":"Draft"})
    a.policy["work_profiles"]["planner"]={"actor":"editor","profile":str(cfg)}
    seen=[]
    class Remote:
        def __init__(self,url,credential):assert url=="https://fixture.invalid" and credential=="fixture-credential"
        def pin_authority(self,authority):return self
        def work_call(self,*args,**kw):seen.append((args,kw));return {"ok":True}
    monkeypatch.setattr(sdk,"RemoteRegistry",Remote)
    assert a.planning_call("A","create","new",data={"title":"Draft"})=={"ok":True}
    assert seen[-1][0]==("create","s","project")
    assert seen[-1][1]["expected_role"]=="planner" and seen[-1][1]["expected_actor"]=="editor"
    a.planning_call("A","command","edit","project/cards/a.md","v","edit",{"title":"New"})
    assert seen[-1][1]["expected"]=="v"
    with pytest.raises(PermissionError):a.planning_call("B","create","bad",data={"title":"Other"})
    with pytest.raises(PermissionError):a.planning_call("A","command","bad","other/card.md","v","edit")
    with pytest.raises(ValueError):a.planning_call("A","command","bad","project/card.md")
    cfg.write_text(json.dumps({"endpoint":"https://other.invalid","credential":"fixture-credential"}))
    with pytest.raises(PermissionError):a.planning_call("A","create","bad")
    tools={}
    class MCP:
        def tool(self):
            def decorate(f):tools[f.__name__]=f;return f
            return decorate
    g=SimpleNamespace(authority=a,trusted=False)
    register(MCP(),g)
    with pytest.raises(PermissionError):tools["aidford_plan_card"]("A","create","new")

def test_card_comments_name_the_chat():
    from aidford_mcp.canonical_tools import signed
    g=SimpleNamespace(signer=lambda:"owner-web / chat")
    assert signed(g,"comment",{"text":"done \n"})=={"text":"done\n\n_— owner-web / chat_"}
    # The line has no time, so a retry with the same command ID sends the same data.
    assert signed(g,"comment",{"text":"done"})==signed(g,"comment",{"text":"done"})
    assert signed(g,"move",{"status":"done"})=={"status":"done"} and signed(g,"comment",None)=={}
