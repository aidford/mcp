import sys,time
import pytest
from aidford_core.workspace import Workspace
from aidford_core.contracts import SessionContract
from aidford_core.gates import git
from aidford_mcp.gateway import Gateway,Runtime

def make(tmp_path,name):
    repo=tmp_path/name; repo.mkdir()
    git(repo,"init");git(repo,"config","user.name","Test");git(repo,"config","user.email","test@example.invalid")
    (repo/"hello.py").write_text("print('hello')\n")
    git(repo,"add",".");git(repo,"commit","-m","base")
    w=Workspace(repo,name,tmp_path/(name+"-data"));w.init_notes()
    return w

def wait(r,id):
    end=time.monotonic()+25
    while time.monotonic()<end:
        s=r.status(id)
        if s["state"] not in {"queued","running"}:return s
        time.sleep(.2)
    raise AssertionError(r.status(id))

def test_runtime_batch_idempotent(tmp_path):
    w=make(tmp_path,"Demo"); r=Runtime(w)
    commands=["from pathlib import Path; Path('count.txt').open('a').write('x'); print('first')","print('second')"]
    r.start("batch001",commands,"python",15)
    s=wait(r,"batch001")
    assert s["state"]=="succeeded",s
    assert "first" in s["output"] and "second" in s["output"]
    assert Runtime(w).start("batch001",commands,"python",15)["state"]=="succeeded"
    assert (w.repo/"count.txt").read_text()=="x"
    with pytest.raises(ValueError): r.start("batch001",["print(2)"],"python",15)
    r.start("batch002",["raise SystemExit(7)","print('never')"],"python",15)
    s=wait(r,"batch002");assert s["state"]=="failed" and s["exit_code"]==7 and "never" not in s["output"]

def test_cancel_timeout(tmp_path):
    w=make(tmp_path,"Demo");r=Runtime(w)
    r.start("cancel001",["import time; time.sleep(60)"],"python",20)
    r.cancel("cancel001")
    assert wait(r,"cancel001")["state"]=="cancelled"
    r.start("timeout01",["import time; time.sleep(60)"],"python",1)
    assert wait(r,"timeout01")["state"]=="timed_out"

def test_gateway_context_and_registry(tmp_path):
    import json
    a=make(tmp_path,"One");b=make(tmp_path,"Two")
    reg=tmp_path/"registry.json";reg.write_text(json.dumps({"Two":{"repo":str(b.repo),"data":str(b.data)}}))
    s=SessionContract(id="worker1",provider="chatgpt",project="One",role="worker")
    g=Gateway(a,s,reg)
    assert list(g.workspaces)==["One","Two"]
    b.memory.task_add("Two","Existing work","Body","owner")
    left = g.context("Two",chat_id="browser-left")
    right = g.context("Two",chat_id="browser-right")
    assert left["project"] == "Two"
    assert left["session"]["project"] == "Two"
    assert left["session"]["id"] != right["session"]["id"]
    assert g.register_chat("Two","browser-left").id == left["session"]["id"]
    assert a.state.sessions() == []
    assert {r["session"]["id"] for r in b.state.sessions()} == {left["session"]["id"], right["session"]["id"]}
    assert g.cards("Two")["total_cards"] == 1
    assert g.cards("One")["total_cards"] == 0
    assert g.completion("Two")["contracts_complete"] is False
    with pytest.raises(PermissionError):g.runtime("Two")
    with pytest.raises(KeyError):g.workspace("other")
    observer=SessionContract(id="observer1",provider="chatgpt",project="One",role="observer")
    with pytest.raises(PermissionError):Gateway(a,observer,reg,True).runtime("One")


def test_checkpoint_cas_and_resume(tmp_path):
    w=make(tmp_path,"Demo")
    a=SessionContract(id="chat-a",provider="chatgpt",project="Demo",role="worker")
    b=SessionContract(id="chat-b",provider="chatgpt",project="Demo",role="worker")
    g=Gateway(w,a)
    c=g.checkpoint("browser01","Initial",["Continue"],[],expected_revision=0)
    assert c["revision"]==1
    assert g.checkpoint("browser01","Initial",["Continue"],[],expected_revision=0)==c
    h=Gateway(w,b)
    assert h.resume("browser01")["checkpoint"]==c
    with pytest.raises(ValueError): h.checkpoint("browser01","Other",[],[],expected_revision=0)
    assert h.checkpoint("browser01","Other",[],[],expected_revision=1)["revision"]==2

def test_runtime_serializes_by_default(tmp_path):
    w=make(tmp_path,"Demo");r=Runtime(w)
    r.start("serial01",["import time; time.sleep(60)"],"python",20)
    try:
        assert r.start("serial02",["print(2)"],"python",10)["state"] == "queued"
        r.start("serial03",["print(3)"],"python",10,parallel=True)
        assert wait(r,"serial03")["state"]=="succeeded"
    finally:
        r.cancel("serial01")
        assert wait(r,"serial01")["state"]=="cancelled"
        assert wait(r,"serial02")["state"]=="succeeded"


def test_trusted_mcp_reconnect(tmp_path):
    import anyio,json,subprocess,sqlite3
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    w=make(tmp_path,"Demo")
    params=StdioServerParameters(command=sys.executable,args=["-m","aidford_mcp.cli","--repo",str(w.repo),"--project","Demo","--data",str(w.data),"serve","--session","browser1","--trusted-runtime"])
    async def scenario():
        async with stdio_client(params) as (read,write):
            async with ClientSession(read,write) as session:
                await session.initialize()
                assert "aidford_run" in {t.name for t in (await session.list_tools()).tools}
                a={"job_id":"reconnect01","command":"import time; time.sleep(1); print('alive')","shell":"python"}
                r=await session.call_tool("aidford_run",a)
                assert not r.isError,r
                assert (r.structuredContent or json.loads(r.content[0].text))["job_id"]=="reconnect01"
        async with stdio_client(params) as (read,write):
            async with ClientSession(read,write) as session:
                await session.initialize()
                with anyio.fail_after(20):
                    while True:
                        r=await session.call_tool("aidford_status",{"job_id":"reconnect01"})
                        assert not r.isError,r
                        data=r.structuredContent or json.loads(r.content[0].text)
                        if data["state"] not in {"queued","running"}:break
                        await anyio.sleep(.2)
                assert data["state"]=="succeeded" and "alive" in data["output"]
                r=await session.call_tool("aidford_run",a)
                assert not r.isError and (r.structuredContent or json.loads(r.content[0].text))["state"]=="succeeded"
    host=subprocess.Popen([sys.executable,"-m","aidford_mcp.cli","--repo",str(w.repo),"--project","Demo","--data",str(w.data),"runtime-host"],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        runtime=Runtime(w,external=True)
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            with runtime.connect() as c:
                if c.execute("SELECT heartbeat FROM runtime_host WHERE id=1").fetchone():break
            time.sleep(.1)
        else:raise AssertionError("runtime host failed to start")
        anyio.run(scenario)
    finally:
        host.terminate();host.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console behavior")
def test_runtime_worker_command_has_no_console(tmp_path):
    runtime = Runtime(make(tmp_path, "Demo"))
    runtime.start(
        "windows-no-console",
        ["import ctypes, sys; from pathlib import Path; print('executable:', Path(sys.executable).name); print('console:', bool(ctypes.windll.kernel32.GetConsoleWindow()))"],
        "python",
        15,
    )
    status = wait(runtime, "windows-no-console")
    assert status["state"] == "succeeded", status
    assert "console: False" in status["output"]
    assert "executable: pythonw.exe" in status["output"]
