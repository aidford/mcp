import json,hashlib,socket,threading,time
from types import SimpleNamespace
import pytest
from aidford_core.spaces import SpaceRegistry,Principal
from aidford_core.service import make_app
from aidford_core.work import Tracker
from aidford_mcp.canonical import Authority
from aidford_core.memory import Conflict
from aidford_core.remote import RemoteRegistry

def test_remote_authority_uses_scoped_work(tmp_path):
    uvicorn=pytest.importorskip("uvicorn")
    r=SpaceRegistry(tmp_path/"core");owner=Principal(subject="fixture")
    t=Tracker(r,owner);p=t.project("Demo")
    c=t.create(p["space"],p["path"],"Task",mode="bot")
    c=t.command(c["space"],c["path"],c["version"],"start",{},"human","start")
    repo=tmp_path/"repo";repo.mkdir()
    sock=socket.socket();sock.bind(("127.0.0.1",0));sock.listen(128)
    url="http://127.0.0.1:"+str(sock.getsockname()[1])
    f=tmp_path/"bindings.json"
    tokens={k:str(i)*48 for i,k in enumerate(("memory","reader","bot"),1)}
    rows=[]
    for k,v in tokens.items():
        row=dict(subject=owner.subject,digest=hashlib.sha256(v.encode()).hexdigest(),spaces=[p["space"]],capabilities=["read","write"])
        if k!="memory":row.update(work_role="human" if k=="reader" else "bot",work_actor="reader" if k=="reader" else "chat-fixture",work_projects=[p["path"]])
        rows.append(row)
    f.write_text(json.dumps(rows))
    server=uvicorn.Server(uvicorn.Config(make_app(r.root,f),log_level="error",access_log=False))
    thread=threading.Thread(target=lambda:server.run(sockets=[sock]),daemon=True);thread.start()
    try:
        deadline=time.monotonic()+10
        while not server.started and time.monotonic()<deadline:time.sleep(.05)
        assert server.started
        auth=RemoteRegistry(url,tokens["memory"]).call("authority")
        mem=tmp_path/"memory.json";mem.write_text(json.dumps({"endpoint":url,"owner":tokens["memory"]}))
        bind=tmp_path/"owner.json";bind.write_text(json.dumps({"owner":owner.subject}))
        profiles={}
        for k in ("reader","bot"):
            profile=tmp_path/(k+".json");profile.write_text(json.dumps({"endpoint":url,"credential":tokens[k]}));profiles[k]=str(profile)
        policy=tmp_path/"authority.json"
        cfg=dict(schema=1,epoch="fixture",projects={"demo":{"space":p["space"],"path":p["path"],"repo":str(repo)}},owner_connection=str(mem),owner_binding=str(bind),connection_id=Authority._connection(url,owner.subject),server_authority=auth,work_profiles={"reader":profiles["reader"],"actors":{"chat-fixture":profiles["bot"]}})
        policy.write_text(json.dumps(cfg,ensure_ascii=False),encoding="utf8")
        a=Authority(policy,{"demo":SimpleNamespace(repo=repo)})
        assert a.tasks("demo")[0]["version"]==c["version"]
        with pytest.raises(PermissionError,match="no approved Work identity"):
            a.command("demo",c["path"],c["version"],"claim",{"ttl":120},"unknown","foreign")
        c=a.command("demo",c["path"],c["version"],"claim",{"ttl":120},"chat-fixture","claim")
        c=a.command("demo",c["path"],c["version"],"plan",{"criteria":["test"]},"chat-fixture","plan")
        assert t.get(c["space"],c["path"])==c
        assert a.job_binding("demo",c["path"],c["version"],"chat-fixture")["lease_id"]==c["lease"]["id"]
        # Revoking the profile's binding on Core stops new actions.
        f.write_text(json.dumps(rows[:2]))
        with pytest.raises(PermissionError):
            a.command("demo",c["path"],c["version"],"checkpoint",{"text":"no"},"chat-fixture","revoked")
    finally:
        server.should_exit=True;thread.join(10);sock.close()
