import asyncio,os,secrets,socket,subprocess,sys,time
import httpx
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from aidford_core.workspace import Workspace
from aidford_core.gates import git

def test_real_http_sessions(tmp_path):
    r=tmp_path/"repo";r.mkdir()
    git(r,"init");git(r,"config","user.name","Fixture");git(r,"config","user.email","fixture@example.invalid")
    (r/"app.py").write_text("answer=0\n");git(r,"add",".");git(r,"commit","-m","fixture")
    w=Workspace(r,"Demo",tmp_path/"data");w.init_notes()
    processes=[]
    def start(id,role):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
        url=f"http://127.0.0.1:{port}/mcp"
        credential=secrets.token_urlsafe(32)
        p=subprocess.Popen([sys.executable,"-m","aidford_mcp.cli","--repo",str(r),"--project","Demo","--data",str(w.data),"serve","--session",id,"--role",role,"--transport","streamable-http","--port",str(port)],env=dict(os.environ,AIDFORD_MCP_HTTP_TOKEN=credential),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        processes.append(p)
        for _ in range(60):
            if p.poll() is not None:raise RuntimeError("HTTP MCP exited")
            try:
                with httpx.Client(timeout=1,trust_env=False) as c:
                    if c.get(url).status_code==401:break
            except httpx.HTTPError:pass
            time.sleep(.2)
        else:raise RuntimeError("HTTP MCP not listening")
        return url,{"Authorization":"Bearer "+credential}
    async def run(a,b):
        async with httpx2.AsyncClient(headers=a[1],timeout=httpx2.Timeout(30,read=60)) as ha, streamable_http_client(a[0],http_client=ha) as (ar,aw):
            async with ClientSession(ar,aw) as worker:
                await worker.initialize()
                res=await worker.call_tool("memory_handoff",{"text":"fixture evidence"})
                assert not res.is_error,res
                async with httpx2.AsyncClient(headers=b[1],timeout=httpx2.Timeout(30,read=60)) as hb, streamable_http_client(b[0],http_client=hb) as (br,bw):
                    async with ClientSession(br,bw) as observer:
                        await observer.initialize()
                        result=await observer.call_tool("memory_brief",{})
                        assert not result.is_error and "fixture evidence" in str(result)
                        deny=await observer.call_tool("memory_handoff",{"text":"forbidden"})
                        assert deny.is_error
                        reg=await observer.call_tool("session_registry",{})
                        assert not reg.is_error and "worker-a" in str(reg) and "observer-b" in str(reg)
                        events=await observer.call_tool("session_events",{"since":0})
                        assert not events.is_error and "next_since" in str(events)
    try:
        a=start("worker-a","worker");b=start("observer-b","observer")
        asyncio.run(run(a,b))
    finally:
        for p in processes:
            p.terminate()
            p.wait(timeout=15)
