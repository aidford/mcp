import pytest,os
from aidford_core.spaces import SpaceRegistry,Principal,NoteRef
from aidford_core.memory import Conflict
from aidford_core.migration import import_vault,verify_import

def ref(s,path="Notes/Test.md"):return NoteRef(space_id=s.id,path=path)

def test_acl_revocation_and_restart(tmp_path):
    r=SpaceRegistry(tmp_path/"registry");a,b,c=map(lambda s:Principal(subject=s),["owner","member","stranger"])
    s=r.create(a,"shared","Family");p=r.create(a,"private","Private")
    n=r.write(a,ref(s),"hello [[Other]]")
    r.write(a,ref(s,"Notes/Other.md"),"other")
    r.write(a,ref(p),"privateword")
    assert not r.list(b)
    for f in [lambda:r.read(c,ref(s)),lambda:r.search(c,s.id,"hello"),lambda:r.graph(c,s.id),lambda:r.changes(c,s.id),lambda:r.export(c,s.id),lambda:r.notes(c,s.id),lambda:r.audit(c,s.id)]:
        with pytest.raises(PermissionError):f()
    with pytest.raises(PermissionError):r.grant(a,p.id,b.subject,["read"],p.revision)
    s=r.grant(a,s.id,b.subject,["read"],s.revision)
    assert r.read(b,ref(s))["text"]=="hello [[Other]]"
    assert r.search(b,s.id,"hello")[0]["ref"]["space_id"]==s.id
    assert not r.search(b,s.id,"privateword")
    assert r.graph(b,s.id)[0]["target"]["path"]=="Notes/Other.md"
    with pytest.raises(PermissionError):r.write(b,ref(s),"new","replace",n["version"])
    with pytest.raises(PermissionError):r.export(b,s.id)
    with pytest.raises(PermissionError):r.grant(b,s.id,c.subject,["read"],s.revision)
    s=r.grant(a,s.id,b.subject,["read","write","export"],s.revision)
    r.write(b,ref(s),"new","append",n["version"])
    with pytest.raises(Conflict):r.write(b,ref(s),"stale","replace",n["version"])
    copy=r.import_copy(b,r.export(b,s.id))
    assert copy.owner=="member" and copy.id!=s.id
    s=r.revoke(a,s.id,b.subject,s.revision)
    r=SpaceRegistry(tmp_path/"registry")
    for f in [lambda:r.read(b,ref(s)),lambda:r.search(b,s.id,"hello"),lambda:r.graph(b,s.id),lambda:r.changes(b,s.id),lambda:r.export(b,s.id),lambda:r.write(b,ref(s),"oops")]:
        with pytest.raises(PermissionError):f()
    assert [x.id for x in r.list(b)]==[copy.id]
    assert any(e["action"]=="revoke" for e in r.audit(a,s.id)["events"])

def test_path_isolation_and_external_edits(tmp_path):
    r=SpaceRegistry(tmp_path/"registry");a=Principal(subject="owner")
    s=r.create(a,"private","A")
    for path in ["../outside.md","/root.md","a/../outside.md",".hidden/a.md","C:/a.md","a//b.md","NUL.md"]:
        with pytest.raises(ValueError):ref(s,path)
    with pytest.raises(PermissionError):r.write(a,ref(s,"System/Hidden.md"),"secret")
    n=r.write(a,ref(s),"before")
    file=r.spaces/s.id/"notes/Notes/Test.md"
    file.write_text("after",encoding="utf8")
    assert r.search(a,s.id,"after")
    assert not r.search(a,s.id,"before")
    assert r.changes(a,s.id)["events"][-1]["actor"]=="external"
    with pytest.raises(Conflict):r.delete(a,ref(s),n["version"])
    fresh=r.read(a,ref(s))
    r.delete(a,ref(s),fresh["version"])
    assert not r.search(a,s.id,"after")
    r.write(a,ref(s),"case")
    with pytest.raises(PermissionError):r.write(a,ref(s,"Notes/test.md"),"alias")
    outside=tmp_path/"outside.md";outside.write_text("outsideword")
    try:os.link(outside,file.parent/"linked.md")
    except OSError:pytest.skip("hard links unavailable")
    with pytest.raises(PermissionError):r.read(a,ref(s,"Notes/linked.md"))
    assert not r.search(a,s.id,"outsideword")

def test_complete_vault_copy(tmp_path):
    source=tmp_path/"legacy";source.mkdir()
    for name,data in {"Личное/Заметка.md":b"# Private\r\n[[Other]]\r\n","Личное/Other.md":b"other","Projects/Board.base":b"views: []","Attachments/image.bin":bytes(range(256)),"System/Settings.md":b"systemonly",".obsidian/settings.json":b"{}"}.items():
        p=source/name;p.parent.mkdir(exist_ok=True);p.write_bytes(data)
    (source/"Empty").mkdir()
    r=SpaceRegistry(tmp_path/"registry");a=Principal(subject="owner");b=Principal(subject="stranger")
    s,summary=import_vault(r,a,source)
    assert summary["files"]==6 and summary["markdown"]==3
    assert verify_import(r,a,s.id)["verified"]
    assert len(r.notes(a,s.id))==2 and r.search(a,s.id,"Private")
    assert not r.search(a,s.id,"systemonly")
    assert verify_import(r,a,s.id)["verified"]
    assert len(r.graph(a,s.id))==1
    with pytest.raises(PermissionError):r.notes(b,s.id)
    with pytest.raises(PermissionError):verify_import(r,b,s.id)
    with pytest.raises(PermissionError):r.grant(a,s.id,b.subject,["read"],s.revision)
    assert (r.spaces/s.id/"notes/Attachments/image.bin").read_bytes()==bytes(range(256))
    assert (source/"Личное/Заметка.md").read_bytes()==b"# Private\r\n[[Other]]\r\n"


def test_ordinary_attachment_acl(tmp_path):
    from aidford_core.spaces import AssetRef
    r=SpaceRegistry(tmp_path/"registry");a=Principal(subject="owner");b=Principal(subject="member")
    s=r.create(a,"project","Board")
    v=AssetRef(space_id=s.id,path="Boards/Tasks.base")
    n=r.write_asset(a,v,b"views: []")
    s=r.grant(a,s.id,b.subject,["read"],s.revision)
    assert r.read_asset(b,v)["data"]==b"views: []"
    with pytest.raises(PermissionError):r.write_asset(b,v,b"bad","replace",n["version"])
    with pytest.raises(Conflict):r.write_asset(a,v,b"bad","replace","wrong")
    r.write_asset(a,v,b"views: [updated]","replace",n["version"])
    s=r.revoke(a,s.id,b.subject,s.revision)
    with pytest.raises(PermissionError):r.read_asset(b,v)
    with pytest.raises(ValueError):AssetRef(space_id=s.id,path="unrecognized.dat")


def test_full_backup_restore_and_tamper(tmp_path):
    from aidford_core.migration import backup_vault,restore_vault
    from aidford_core.spaces import AssetRef
    r=SpaceRegistry(tmp_path/"registry");a=Principal(subject="owner");b=Principal(subject="other")
    source=tmp_path/"source";source.mkdir();(source/"note.md").write_bytes(b"original\r\n")
    (source/"board.base").write_bytes(b"views: []");(source/".meta").mkdir()
    (source/".meta"/"settings.json").write_bytes(b"{}")
    s,_=import_vault(r,a,source)
    assert r.search(a,s.id,"original")
    assert r.assets(a,s.id)[0]["ref"]["path"]=="board.base"
    with pytest.raises(PermissionError):backup_vault(r,b,s.id,tmp_path/"denied")
    backup=tmp_path/"backup"
    assert backup_vault(r,a,s.id,backup)["verified"]
    restored,_=restore_vault(r,a,backup)
    assert restored.id!=s.id and verify_import(r,a,restored.id)["verified"]
    assert (r.spaces/restored.id/"notes/note.md").read_bytes()==b"original\r\n"
    assert r.read_asset(a,AssetRef(space_id=restored.id,path="board.base"))["data"]==b"views: []"
    before=len(r.list(a));(backup/"vault/note.md").write_text("changed")
    with pytest.raises(ValueError):restore_vault(r,a,backup)
    assert len(r.list(a))==before
