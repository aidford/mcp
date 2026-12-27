import json,time
from pathlib import Path
from types import SimpleNamespace
import pytest
pytest.importorskip("aidford_core", reason="owner and remote modes need the private Core package")
from aidford_core.spaces import SpaceRegistry,Principal,NoteRef
from aidford_core.memory import Conflict
from aidford_core.work import Tracker
from aidford_mcp.canonical import Authority
from aidford_mcp.canonical_tools import job_evidence
def fixture(tmp_path):
    r=SpaceRegistry(tmp_path/"core");p=Principal(subject="owner");t=Tracker(r,p)
    pr=t.project("Demo");c=t.create(pr["space"],pr["path"],"Real card",mode="bot")
    repo=tmp_path/"repo";repo.mkdir();ws={"demo":SimpleNamespace(repo=repo)}
    policy=tmp_path/"authority.json"
    cfg={"schema":1,"epoch":"epoch-one","projects":{"demo":{"space":pr["space"],"path":pr["path"],"repo":str(repo)}}}
    policy.write_text(json.dumps(cfg))
    a=Authority(policy,ws,r,p)
    c=t.command(c["space"],c["path"],c["version"],"start",{},"human","start-one")
    c=a.command("demo",c["path"],c["version"],"claim",{"ttl":300},"chat-one","claim-one")
    c=a.command("demo",c["path"],c["version"],"plan",{"criteria":["test"]},"chat-one","plan-one")
    return a,t,c,policy,cfg
def test_authority_canonical_cards_and_stale_epoch(tmp_path):
    a,t,c,policy,cfg=fixture(tmp_path)
    assert a.tasks("demo")[0]["version"]==c["version"]
    with pytest.raises(PermissionError):a.write("demo",c["path"],"bypass","replace",c["version"])
    with pytest.raises(PermissionError):a.job_binding("demo",c["path"],c["version"],"other")
    b=a.job_binding("demo",c["path"],c["version"],"chat-one")
    assert b["card_id"]==c["id"] and b["lease_id"]==c["lease"]["id"]
    updated=t.command(c["space"],c["path"],c["version"],"pause",{},"human","pause-one")
    with pytest.raises(Conflict):a.command("demo",c["path"],c["version"],"checkpoint",{"text":"stale"},"chat-one","stale-one")
    cfg["epoch"]="epoch-two";policy.write_text(json.dumps(cfg))
    with pytest.raises(PermissionError):a.card("demo",c["path"])
def test_notes_are_scoped_and_version_checked(tmp_path):
    a,t,c,policy,cfg=fixture(tmp_path);base=a.binding("demo")["path"]
    n=a.write("demo",base+"/Note.md","first","create")
    n2=a.write("demo",base+"/Note.md","second","replace",n["version"])
    assert a.read("demo",base+"/Note.md")["version"]==n2["version"]
    with pytest.raises(Conflict):a.write("demo",base+"/Note.md","third","replace",n["version"])
    with pytest.raises(PermissionError):a.read("demo","\u041f\u0440\u043e\u0435\u043a\u0442\u044b/Other/Other.md")
