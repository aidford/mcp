import json,hashlib
from fastapi.testclient import TestClient
from aidford_core.service import make_app
from aidford_core.spaces import SpaceRegistry,Principal,NoteRef

def test_network_scope_and_revision(tmp_path):
    root=tmp_path/"data";r=SpaceRegistry(root);owner=Principal(subject="owner")
    p=r.create(owner,"private","Private")
    s=r.create(owner,"project","Project")
    n=r.write(owner,NoteRef(space_id=s.id,path="Note.md"),"testword")
    r.write(owner,NoteRef(space_id=p.id,path="Private.md"),"privateword")
    a,b="a"*48,"b"*48
    f=tmp_path/"bindings.json"
    def bind(token,spaces,caps):return {"subject":"owner","digest":hashlib.sha256(token.encode()).hexdigest(),"spaces":spaces,"capabilities":caps}
    f.write_text(json.dumps([bind(a,None,["read","write","admin","export"]),bind(b,[s.id],["read"])]))
    c=TestClient(make_app(root,f))
    def call(op,token=None,**kw):
        return c.post("/v1/spaces",json={"operation":op,**kw},headers={"Authorization":"Bearer "+token} if token else {})
    assert call("list").status_code==401
    assert len(call("list",a).json())==2
    assert [x["id"] for x in call("list",b).json()]==[s.id]
    assert call("search",b,space_id=p.id,query="privateword").status_code==403
    assert call("read",b,space_id=s.id,path="Note.md").json()["text"]=="testword"
    assert call("write",b,space_id=s.id,path="Note.md",text="oops",mode="replace",expected=n["version"]).status_code==403
    assert call("write",a,space_id=s.id,path="Note.md",text="oops",mode="replace",expected="wrong").status_code==409
    assert call("read",a,space_id=p.id,path="../outside.md").status_code==422
    assert call("list",a,actor="other").status_code==422
    f.write_text(json.dumps([bind(a,None,["read"])]))
    assert call("list",b).status_code==401
    assert call("create",a,title="new").status_code==403
