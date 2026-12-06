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
    async with stdio_client(StdioServerParameters(command=sys.executable,args=args+["--session","chat-fixture","--provider","chatgpt"],env=dict(os.environ))) as (read,write):
        async with ClientSession(read,write) as client:
            await client.initialize()
            names={x.name for x in (await client.list_tools()).tools}
            assert {"aidford_cards","aidford_card","aidford_run_task","aidford_report_task"}<=names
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
        handoff=t.create(p["space"],p["path"],"Cross-session recovery",mode="bot")
        handoff=t.command(handoff["space"],handoff["path"],handoff["version"],
                          "start",{},"human","handoff-start")
        handoff_driver=tmp_path/"handoff_protocol.py"
        handoff_driver.write_text("""import asyncio, os, sys, json
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from contextlib import asynccontextmanager
args, task = json.loads(sys.argv[1])
base = dict(project="demo", path=task["path"])

@asynccontextmanager
async def connection(identity, provider, role="worker"):
    p = StdioServerParameters(command=sys.executable,
        args=args+["--session",identity,"--provider",provider,"--role",role],
        env=dict(os.environ))
    async with stdio_client(p) as (read,write):
        async with ClientSession(read,write) as client:
            await client.initialize()
            yield client

async def call(client,name,kwargs):
    res=await client.call_tool(name,kwargs)
    assert not res.isError,res
    return res.structuredContent or json.loads(res.content[0].text)

async def protocol():
    async with connection("chat-fixture","chatgpt") as client:
        card=await call(client,"aidford_card",dict(base,operation="command",version=task["version"],
                       action="claim",data={"ttl":300},command_id="handoff-claim"))
        card=await call(client,"aidford_card",dict(base,operation="command",version=card["version"],
                       action="plan",data={"criteria":["proof file exists"]},command_id="handoff-plan"))
        job=await call(client,"aidford_run_task",dict(base,version=card["version"],
                     job_id="handoff-real-job",shell="python",timeout=30,
                     command="from pathlib import Path; Path('handoff-proof.txt').write_text('real execution', encoding='utf-8')"))
        for _ in range(150):
            job=await call(client,"aidford_status",{"project":"demo","job_id":"handoff-real-job"})
            if job["state"] not in {"queued","running"}:break
            await asyncio.sleep(.2)
        assert job["state"]=="succeeded" and job["exit_code"]==0,job
        report=dict(base,version=card["version"],job_ids=["handoff-real-job"],
                    command_id="handoff-submit",submit=True,summary="Proof generated",
                    next_steps=["Verify proof file independently"],references=["handoff-proof.txt"])
        # Do not consume the result: new sessions must recover from Core, not a transcript.
        sent=await client.call_tool("aidford_report_task",report)
        assert not sent.isError,sent
    async with connection("fresh-observer","claude","observer") as client:
        current=await call(client,"aidford_card",dict(base,operation="resume"))
        assert current["card"]["execution"]=="verification"
        assert not current["card"].get("lease")
        assert current["readiness"]["verifiable"] is True
        assert current["last_command_id"]=="handoff-submit"
        assert current["runtime_jobs"] is None
        payload=json.loads(current["card"]["result"])
        assert payload["summary"]=="Proof generated"
        assert payload["next_steps"]==["Verify proof file independently"]
        assert payload["reported_references"]==["handoff-proof.txt"]
        assert payload["jobs"][0]["exit_code"]==0
        assert len(current["card"]["result_versions"])==1
        receipt=await call(client,"aidford_card",dict(base,operation="receipt",command_id="handoff-submit"))
        assert receipt["actor"]=="chat-fixture" and receipt["action"]=="submit"
        denied=await client.call_tool("aidford_report_task",dict(report,chat_id="chat-fixture"))
        assert denied.isError
    async with connection("chat-fixture","chatgpt") as client:
        replay=await call(client,"aidford_report_task",report)
        assert replay==current["card"]
        wrong=await client.call_tool("aidford_report_task",dict(report,summary="changed"))
        assert wrong.isError
        resumed=await call(client,"aidford_card",dict(base,operation="resume"))
        assert resumed["card"]==current["card"]
        jobs=resumed["runtime_jobs"]["jobs"]
        assert len(jobs)==1 and jobs[0]["job_id"]=="handoff-real-job"
        assert jobs[0]["state"]=="succeeded" and jobs[0]["current_lease"] is False
asyncio.run(protocol())
""",encoding="utf8")
        subprocess.run([os.environ.get("AIDFORD_TEST_MCP_PYTHON",sys.executable),
                        str(handoff_driver),json.dumps([args,handoff])],
                       env=env,check=True,timeout=120)
        assert (repo/"handoff-proof.txt").read_text(encoding="utf8")=="real execution"
        recovered=t.get(handoff["space"],handoff["path"])
        assert recovered["execution"]=="verification" and len(recovered["result_versions"])==1
        # Revoking the profile's binding on Core stops new actions.
        f.write_text(json.dumps(rows[:2]))
        with pytest.raises(PermissionError):
            a.command("demo",c["path"],c["version"],"checkpoint",{"text":"no"},who,"revoked")
        with pytest.raises(PermissionError):
            a.job_binding("demo",c["path"],c["version"],who)
    finally:
        server.should_exit=True;thread.join(10);sock.close()
