import sys, subprocess, json, queue, threading, os
from aidford_mcp.local.workspace import Workspace
from aidford_mcp.local.gates import git

def test_real_mcp_to_integrated_commit(tmp_path):
    repo=tmp_path/"repo"; repo.mkdir()
    git(repo,"init"); git(repo,"config","user.name","Test"); git(repo,"config","user.email","test@example.invalid")
    (repo/"src").mkdir(); (repo/"tests").mkdir()
    (repo/"src"/"app.py").write_text("def answer(): return 0\n")
    (repo/"tests"/"test_app.py").write_text("import runpy\nfrom pathlib import Path\ndef test_answer(): assert runpy.run_path(str(Path(__file__).parents[1]/'src'/'app.py'))['answer']()==42\n")
    git(repo,"add","."); git(repo,"commit","-m","base")
    w=Workspace(repo,"Demo",tmp_path/"data"); w.init_notes()
    c=w.contract("task1","Return 42",["src"],["tests/test_app.py"])
    args=[sys.executable,"-u","-m","aidford_mcp.cli","--repo",str(repo),"--project","Demo","--data",str(w.data),"serve","--session","agent1"]
    p=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding="utf-8",env=dict(os.environ,PYTHONUTF8="1"))
    q=queue.Queue(); errors=[]
    def read(stream,out):
        for line in stream: out(line)
    threading.Thread(target=read,args=(p.stdout,q.put),daemon=True).start()
    threading.Thread(target=read,args=(p.stderr,errors.append),daemon=True).start()
    def send(msg):
        p.stdin.write(json.dumps(msg)+"\n"); p.stdin.flush()
    counter=0
    def req(method,params):
        nonlocal counter
        counter+=1
        send({"jsonrpc":"2.0","id":counter,"method":method,"params":params})
        try:r=json.loads(q.get(timeout=70))
        except queue.Empty:raise AssertionError("MCP timeout: "+"".join(errors)[-2000:])
        assert r.get("id")==counter and "error" not in r,r
        return r["result"]
    def call(name,args=None,deny=False):
        r=req("tools/call",{"name":name,"arguments":args or {}})
        if deny: assert r.get("isError"),r; return
        assert not r.get("isError"),r
        return r.get("structuredContent") or json.loads(r["content"][0]["text"])
    try:
        req("initialize",{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}})
        send({"jsonrpc":"2.0","method":"notifications/initialized"})
        names={t["name"] for t in req("tools/list",{})["tools"]}
        assert "submit_candidate" in names and "exec" not in names
        assert call("memory_brief")["project"]=="Demo"
        assert call("aidford_context")["project"]=="Demo"
        assert call("aidford_grep",{"query":"def answer"})["matches"][0]["path"]=="src/app.py"
        assert call("aidford_read",{"paths":["src/app.py"]})["files"][0]["text"]=="def answer(): return 0"
        assert "aidford_run" not in names
        run=call("aidford_checkpoint",{"run_id":"browser01","summary":"Started","next_steps":["Continue"],"job_ids":[],"expected_revision":0})
        assert run["revision"]==1
        assert call("aidford_resume",{"run_id":"browser01"})["checkpoint"]["summary"]=="Started"
        lease=call("claim_contract",{"task_id":"task1"}); f=lease["fence"]
        src=call("read_file",{"path":"src/app.py","task_id":"task1","fence":f})
        call("write_file",{"task_id":"task1","fence":f,"path":"tests/test_app.py","text":"pass"},True)
        call("write_file",{"task_id":"task1","fence":f,"path":"src/app.py","text":"def answer(): return 42\n","expected_sha256":src["sha256"]})
        result=call("submit_candidate",{"task_id":"task1","fence":f})
        assert result["evidence"]["tests"]["red"]["exit"]==1
        assert result["evidence"]["tests"]["green"]["exit"]==0
    finally:
        p.terminate(); p.wait(timeout=10)
    sha=result["candidate"]
    assert git(repo,"rev-parse","HEAD")==c.base_sha
    w.review("task1",sha,"Independent fixture review")
    assert w.integrate("task1")==sha
