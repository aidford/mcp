"""Standalone use: no Aidford Core package, a default setup, two layouts of notes, and acceptance by another session."""
import json,os,subprocess,sys
from pathlib import Path
import anyio
import pytest
from aidford_mcp import setup as first_run
from aidford_mcp.cli import main
from aidford_mcp.gateway import Gateway
from aidford_mcp.local import gates
from aidford_mcp.local.contracts import SessionContract
from aidford_mcp.local.gates import git
from aidford_mcp.local.memory import Conflict,Memory
from aidford_mcp.local.state import StateConflict
from aidford_mcp.local.workspace import Workspace

APP_TEST="from app import answer\ndef test_answer(): assert answer()==42\n"

def repository(tmp_path,name="shop"):
    repo=tmp_path/name;(repo/"tests").mkdir(parents=True)
    git(repo,"init");git(repo,"config","user.name","Test");git(repo,"config","user.email","test@example.invalid")
    git(repo,"config","core.autocrlf","false")
    (repo/"app.py").write_text("def answer(): return 0\n",newline="\n")
    (repo/"tests"/"test_app.py").write_text(APP_TEST,newline="\n")
    git(repo,"add",".");git(repo,"commit","-m","base")
    return repo

def test_every_local_command_works_without_core(tmp_path):
    """A process where aidford_core cannot be imported still imports the server and answers a first context."""
    repo=repository(tmp_path)
    code=f"""
import sys
class Block:
    def find_spec(self,name,path=None,target=None):
        if name.split('.')[0]=='aidford_core':raise ModuleNotFoundError(name,name='aidford_core')
sys.meta_path.insert(0,Block())
from aidford_mcp.cli import server
from aidford_mcp.gateway import Gateway
from aidford_mcp.local.contracts import SessionContract
from aidford_mcp.local.workspace import Workspace
w=Workspace({str(repo)!r},'shop',{str(tmp_path/'data')!r});w.init_notes()
s=SessionContract(id='session-1',provider='test',project='shop',role='worker')
server(w,s)
assert Gateway(w,s).context('shop')['project']=='shop'
assert not [m for m in sys.modules if m.startswith('aidford_core')]
"""
    subprocess.run([sys.executable,"-c",code],check=True,timeout=60)

def test_owner_mode_never_falls_back_to_local_notes(tmp_path,monkeypatch):
    w=Workspace(repository(tmp_path),"shop",tmp_path/"data")
    s=SessionContract(id="session-1",provider="test",project="shop",role="worker")
    monkeypatch.setitem(sys.modules,"aidford_core",None)
    for name in [m for m in sys.modules if m=="aidford_mcp.canonical"]:monkeypatch.delitem(sys.modules,name)
    monkeypatch.setenv("AIDFORD_REQUIRE_CANONICAL_MEMORY","1")
    with pytest.raises(PermissionError):Gateway(w,s)
    monkeypatch.delenv("AIDFORD_REQUIRE_CANONICAL_MEMORY")
    registry=tmp_path/"registry.json";registry.write_text("{}")
    assert Gateway(w,s,registry).authority is None
    (tmp_path/"canonical-memory-authority.json").write_text("{}")
    with pytest.raises((PermissionError,KeyError,ValueError)):Gateway(w,s,registry)

def test_new_notes_are_english_and_russian_ones_stay(tmp_path):
    w=Workspace(repository(tmp_path),"shop",tmp_path/"data");w.init_notes()
    assert sorted(p.name for p in (w.memory.root/"Projects"/"shop").iterdir())==["Cards","Cards.base","Decisions.md","HANDOFF.md","State.md","shop.md"]
    card=w.memory.task_add("shop","First","Do it","session-1")
    assert card["path"]=="Projects/shop/Cards/First.md" and w.memory.tasks("shop")[0]["properties"]["status"]=="Queue"
    done=w.memory.task_move(card["path"],"Done","session-1","shop",card["version"])
    assert w.memory.tasks("shop")[0]["properties"]["done"] is True
    with pytest.raises(Conflict):w.memory.task_move(card["path"],"Queue","session-1","shop",card["version"])
    state=w.memory.read("Projects/shop/Decisions.md")
    with pytest.raises(PermissionError):w.memory.write("Projects/shop/Decisions.md","gone","replace","session-1","shop",state["version"])
    old=tmp_path/"old"/"notes";(old/"Проекты"/"shop"/"Задачи").mkdir(parents=True)
    memory=Memory(old)
    assert memory.task_add("shop","Первая","Текст","session-1")["path"]=="Проекты/shop/Задачи/Первая.md"
    assert memory.tasks("shop")[0]["properties"]["status"]=="Очередь"
    with pytest.raises(PermissionError):memory.write("Projects/shop/x.md","x","create","session-1","shop")

def test_setup_defaults_and_reviewer_config(tmp_path,monkeypatch,capsys):
    repo=repository(tmp_path);home=tmp_path/"home";home.mkdir()
    monkeypatch.setattr(Path,"home",lambda:home);monkeypatch.chdir(repo/"tests")
    with pytest.raises(SystemExit):main(["status"])
    assert "run 'aidford-mcp setup'" in capsys.readouterr().err
    assert not (home/first_run.HOME).exists()
    main(["setup"]);out=capsys.readouterr().out
    data=home/first_run.HOME/"shop"
    assert "claude mcp add aidford" in out and str(data) in out and "--strict-mcp-config" in out
    worker=json.loads((data/"claude-worker.json").read_text(encoding="utf8"))["mcpServers"]
    reviewer=json.loads((data/"claude-reviewer.json").read_text(encoding="utf8"))["mcpServers"]
    assert list(worker)==["aidford"] and list(reviewer)==["aidford-review"]
    assert reviewer["aidford-review"]["args"][-2:]==["--role","reviewer"]
    main(["setup"]);capsys.readouterr()
    main(["status"]);assert json.loads(capsys.readouterr().out)["tasks"]==[]
    other=repository(tmp_path/"elsewhere");monkeypatch.chdir(other)
    with pytest.raises(SystemExit):main(["setup"])
    assert "already belongs to" in capsys.readouterr().err
    main(["--project","shop2","setup"]);assert (home/first_run.HOME/"shop2"/"workspace.json").is_file()

def test_setup_refuses_a_wrong_test_interpreter(tmp_path):
    repo=repository(tmp_path)
    with pytest.raises(first_run.SetupError):first_run.find_test_python(repo,tmp_path/"missing-python")
    assert first_run.find_test_python(repo)==(None,None)
    assert first_run.find_test_python(repo,sys.executable)==(str(Path(sys.executable).absolute()),None)

def test_tests_run_with_the_projects_own_interpreter(tmp_path,monkeypatch):
    """A package that only the project's environment has is importable by its tests."""
    repo=repository(tmp_path)
    venv=tmp_path/"project-venv"
    subprocess.run([sys.executable,"-m","venv","--without-pip","--system-site-packages",str(venv)],check=True,timeout=120)
    python=venv/("Scripts/python.exe" if os.name=="nt" else "bin/python")
    site=Path(subprocess.run([str(python),"-c","import sysconfig;print(sysconfig.get_path('purelib'))"],capture_output=True,text=True,check=True).stdout.strip())
    import pytest as installed
    (site/"tests-tools.pth").write_text(str(Path(installed.__file__).parents[1])+"\n")
    (site/"only_here.py").write_text("VALUE=42\n")
    (repo/"tests"/"test_app.py").write_text("import only_here\ndef test_value(): assert only_here.VALUE==42\n")
    if not first_run._has_pytest(python):pytest.skip("no pytest for the second interpreter")
    if gates.LINUX and not gates.find_bwrap():pytest.skip("bubblewrap missing")
    code,out,_=gates.pytest_run(repo,["tests/test_app.py"],60)
    assert code!=0
    if gates.LINUX:
        # In the sandbox only the configured interpreter's own directories exist, so give it pytest of its own.
        import shutil
        source=Path(installed.__file__).parents[1]
        for name in ("pytest","_pytest","pluggy","iniconfig","packaging","pygments"):
            if (source/name).is_dir():shutil.copytree(source/name,site/name,dirs_exist_ok=True)
        if (source/"py.py").is_file():shutil.copy(source/"py.py",site/"py.py")
        (site/"tests-tools.pth").unlink()
    monkeypatch.setenv(gates.TEST_PYTHON,str(python))
    code,out,cases=gates.pytest_run(repo,["tests/test_app.py"],60)
    assert code==0,out
    assert list(cases.values())==["pass"]
    monkeypatch.setenv(gates.TEST_PYTHON,str(tmp_path/"missing"))
    with pytest.raises(gates.GateError):gates.pytest_run(repo,["tests/test_app.py"],60)

def test_two_sessions_memory_and_independent_acceptance(tmp_path):
    """One session proposes and writes, the owner approves in the terminal, a second session accepts, the owner integrates."""
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    repo=repository(tmp_path);data=tmp_path/"data"
    base=["-m","aidford_mcp.cli","--repo",str(repo),"--project","shop","--data",str(data)]
    def cli(*args):
        p=subprocess.run([sys.executable,*base,*args],capture_output=True,text=True,encoding="utf-8",timeout=120)
        assert p.returncode==0,p.stderr
        return p.stdout
    cli("setup")
    def value(result):
        assert not result.isError,result
        if result.structuredContent is not None:
            body=result.structuredContent
            return body["result"] if set(body)=={"result"} else body
        return json.loads(result.content[0].text)
    async def session(role,steps):
        params=StdioServerParameters(command=sys.executable,args=[*base,"serve","--role",role],env={**os.environ})
        async with stdio_client(params) as (read,write):
            async with ClientSession(read,write) as s:
                await s.initialize()
                return await steps(s,{t.name for t in (await s.list_tools()).tools})
    async def propose(s,names):
        assert "review_contract" not in names
        value(await s.call_tool("memory_handoff",{"text":"Prices are stored in cents."}))
        return value(await s.call_tool("propose_contract",{"task_id":"answer-42","goal":"answer returns 42","scope":["app.py"],"existing_tests":["tests/test_app.py"]}))
    digest=anyio.run(session,"worker",propose)["digest"]
    async def early(s,names):
        assert (await s.call_tool("claim_contract",{"task_id":"answer-42"})).isError
    anyio.run(session,"worker",early)
    cli("approve","answer-42",digest)
    async def build(s,names):
        assert "cents" in json.dumps(value(await s.call_tool("aidford_context",{})))
        fence=value(await s.call_tool("claim_contract",{"task_id":"answer-42"}))["fence"]
        old=value(await s.call_tool("read_file",{"path":"app.py","task_id":"answer-42","fence":fence}))
        value(await s.call_tool("write_file",{"task_id":"answer-42","fence":fence,"path":"app.py","text":"def answer(): return 42\n","expected_sha256":old["sha256"]}))
        result=value(await s.call_tool("submit_candidate",{"task_id":"answer-42","fence":fence}))
        assert result["evidence"]["tests"]["red"]["failed"]==1 and result["evidence"]["tests"]["green"]["passed"]==1
        assert (await s.call_tool("review_contract",{"task_id":"answer-42","sha":result["candidate"],"approved":True,"reason":"mine"})).isError
        return result["candidate"]
    sha=anyio.run(session,"worker",build)
    assert "return 0" in (repo/"app.py").read_text()
    async def accept(s,names):
        assert "review_contract" in names
        diff=value(await s.call_tool("candidate_diff",{"task_id":"answer-42"}))
        assert diff["sha"]==sha and "+def answer(): return 42" in diff["diff"]
        assert (await s.call_tool("memory_handoff",{"text":"reviewers do not write"})).isError
        assert (await s.call_tool("review_contract",{"task_id":"answer-42","sha":"0"*40,"approved":True,"reason":"wrong one"})).isError
        return value(await s.call_tool("review_contract",{"task_id":"answer-42","sha":sha,"approved":True,"reason":"Matches the goal, tests pass"}))
    assert anyio.run(session,"reviewer",accept)["status"]=="accepted"
    cli("integrate","answer-42")
    assert "return 42" in (repo/"app.py").read_text() and git(repo,"rev-parse","HEAD")==sha

def test_the_author_cannot_review_even_as_reviewer(tmp_path):
    w=Workspace(repository(tmp_path),"shop",tmp_path/"data")
    w.contract("task-1","Return 42",["app.py"],["tests/test_app.py"])
    worker=SessionContract(id="writer-1",provider="test",project="shop",role="worker")
    fence=w.claim("task-1",worker)["fence"]
    w.state.candidate("task-1","writer-1",fence,"a"*40,{"V0":True,"V1":True,"V2":True})
    with pytest.raises(StateConflict):w.state.review("task-1","writer-1","a"*40,True,"mine")
    with pytest.raises(StateConflict):w.state.register(worker.model_copy(update={"role":"reviewer"}))
