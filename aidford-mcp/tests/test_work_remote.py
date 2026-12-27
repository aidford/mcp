import json,hashlib,socket,threading,time
from types import SimpleNamespace
import pytest
pytest.importorskip("aidford_core", reason="owner and remote modes need the private Core package")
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
    dep=t.create(p["space"],p["path"],"Prerequisite",mode="manual")
    dep=t.command(dep["space"],dep["path"],dep["version"],"move",{"status":"done"},"human","dep-done")
    c=t.command(c["space"],c["path"],c["version"],"link_add",{"kind":"depends_on","path":dep["path"]},"human","dep-link")
    c=t.command(c["space"],c["path"],c["version"],"start",{},"human","start")
    repo=tmp_path/"repo";repo.mkdir()
    sock=socket.socket();sock.bind(("127.0.0.1",0));sock.listen(128)
    url="http://127.0.0.1:"+str(sock.getsockname()[1])
    f=tmp_path/"bindings.json"
    tokens={k:str(i)*48 for i,k in enumerate(("memory","reader","bot"),1)}
    rows=[]
    for k,v in tokens.items():
        row=dict(subject=owner.subject,digest=hashlib.sha256(v.encode()).hexdigest(),spaces=[p["space"]],capabilities=["read"] if k=="reader" else ["read","write"])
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
        assert next(x for x in a.tasks("demo") if x["path"]==c["path"])["version"]==c["version"]
        who="chat-fixture"
        with pytest.raises(PermissionError,match="no approved Work identity"):
            a.command("demo",c["path"],c["version"],"claim",{"ttl":120},"unknown","foreign")
        # Separate interpreter for MCP transport; never mix service dependencies.
        import os,sys,subprocess
        from aidford_core.gates import git
        from aidford_core.workspace import Workspace
        git(repo,"init");git(repo,"config","user.name","Fixture");git(repo,"config","user.email","fixture@example.invalid")
        (repo/"app.py").write_text("answer=42\n")
        git(repo,"add",".");git(repo,"commit","-m","fixture")
        w=Workspace(repo,"demo",tmp_path/"workspace");w.init_notes()
        env=dict(os.environ,AIDFORD_MEMORY_AUTHORITY=str(policy))
        args=["-m","aidford_mcp.cli","--repo",str(repo),"--project","demo","--data",str(w.data),"serve","--trusted-runtime","--runtime-mode","local"]
        q=dict(project="demo",path=c["path"],operation="command",version=c["version"],action="claim",data={"ttl":120},command_id="claim")
        driver=tmp_path/"protocol.py"
        driver.write_text("""import asyncio,os,sys,json
from mcp import ClientSession,StdioServerParameters
from mcp.client.stdio import stdio_client
args,q=json.loads(sys.argv[1])
async def protocol():
    async with stdio_client(StdioServerParameters(command=sys.executable,args=args+["--session","chat-fixture"],env=dict(os.environ))) as (read,write):
        async with ClientSession(read,write) as client:
            await client.initialize()
            names={x.name for x in (await client.list_tools()).tools}
            assert {"aidford_cards","aidford_card","aidford_run_task","aidford_report_task","aidford_brief","aidford_changes","aidford_check"}<=names
            listing=await client.call_tool("aidford_cards",{"project":"demo","limit":1})
            assert not listing.isError,listing
            data=listing.structuredContent or json.loads(listing.content[0].text)
            assert data["total_cards"]==2 and data["more"]
            assert "workflow" not in data["cards"][0]["properties"]
            spoof=await client.call_tool("aidford_card",dict(q,chat_id="other"))
            assert spoof.isError
            result=await client.call_tool("aidford_card",q)
            assert not result.isError,result
    async with stdio_client(StdioServerParameters(command=sys.executable,args=args+["--session","unapproved"],env=dict(os.environ))) as (read,write):
        async with ClientSession(read,write) as client:
            await client.initialize()
            spoof=await client.call_tool("aidford_card",dict(q,chat_id="chat-fixture"))
            assert spoof.isError
asyncio.run(protocol())
""",encoding="utf8")
        subprocess.run([os.environ.get("AIDFORD_TEST_MCP_PYTHON",sys.executable),str(driver),json.dumps([args,q])],env=env,check=True,timeout=60)
        c=a.card("demo",c["path"])
        assert c["lease"]["actor"]=="chat-fixture"
        c=a.command("demo",c["path"],c["version"],"plan",{"criteria":["test"]},who,"plan")
        assert t.get(c["space"],c["path"])==c
        assert a.job_binding("demo",c["path"],c["version"],who)["lease_id"]==c["lease"]["id"]
        dep=t.command(dep["space"],dep["path"],dep["version"],"move",{"status":"working"},"human","dep-reopen")
        with pytest.raises(PermissionError,match="dependency"):
            a.job_binding("demo",c["path"],c["version"],who)
        dep=t.command(dep["space"],dep["path"],dep["version"],"move",{"status":"done"},"human","dep-restore")
        assert a.job_binding("demo",c["path"],c["version"],who)["lease_id"]==c["lease"]["id"]
        # Revoking the profile's binding on Core stops new actions.
        f.write_text(json.dumps(rows[:2]))
        with pytest.raises(PermissionError):
            a.command("demo",c["path"],c["version"],"checkpoint",{"text":"no"},who,"revoked")
        with pytest.raises(PermissionError):
            a.job_binding("demo",c["path"],c["version"],who)
    finally:
        server.should_exit=True;thread.join(10);sock.close()
