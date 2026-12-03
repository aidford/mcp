import hashlib, subprocess, time
from pathlib import Path
import pytest
from aidford_core.contracts import TaskContract, SessionContract, Model, Acceptance, compile_context, relative
from aidford_core.memory import Memory, Conflict
from aidford_core.state import State, StateConflict
from aidford_core.gates import git, verify, v0, GateError

def contract(**kw):
    d=dict(id="t",project="Demo",base_sha="a"*40,goal="Implement function",scope=("src",),acceptance=(Acceptance(path="tests/test_app.py",sha256="b"*64),))
    d.update(kw)
    return TaskContract(**d)

def test_contract_context():
    c=contract()
    with pytest.raises(Exception): c.goal="changed"
    with pytest.raises(ValueError): relative("../outside")
    with pytest.raises(ValueError): relative(".")
    p=compile_context(c,["hello","hello","x"*100000],8192,100)
    assert p["prompt"].count("hello")==1 and p["omitted"]==1
    assert c.model_dump_json() in p["prompt"]
    with pytest.raises(ValueError): compile_context(c,[],1024,950)

def test_memory(tmp_path):
    m=Memory(tmp_path)
    n="Проекты/Demo/Состояние.md"
    first=m.write(n,"hello [[Другая заметка]]","create","alice","Demo")
    assert m.links(n)==["Другая заметка"]
    assert m.search("hello")[0]["path"]==n
    m.write(n,"world","replace","alice","Demo",first["version"])
    with pytest.raises(Conflict): m.write(n,"stale","replace","bob","Demo",first["version"])
    with pytest.raises(PermissionError): m.read("System/private.md")
    with pytest.raises(PermissionError): m.write("Проекты/Other/n.md","x","create","alice","Demo")
    m.handoff("Demo","finished","alice")
    with pytest.raises(PermissionError): m.write("Проекты/Demo/HANDOFF.md","bad","replace","alice","Demo")
    card=m.task_add("Demo","Task","description","alice")
    m.claim(card["path"],"alice","Demo")
    with pytest.raises(Conflict): m.claim(card["path"],"bob","Demo")
    m.release(card["path"],"alice")
    moved=m.task_move(card["path"],"Готово","bob","Demo",card["version"])
    assert m.tasks("Demo")[0]["properties"]["done"] is True
    assert len(m.changes())>=4

def worker(id="w",role="worker",project="Demo"):
    return SessionContract(id=id,provider="test",project=project,role=role)

def test_durable_queue(tmp_path):
    path=tmp_path/"state.sqlite"
    s=State(path); c=contract()
    s.submit(c,"owner"); s.submit(c,"owner")
    with pytest.raises(StateConflict): s.submit(contract(goal="changed"),"owner")
    s.register(worker()); s.register(worker("w2")); s.register(worker("r","reviewer"))
    f=s.claim("t","w",ttl=1)
    with pytest.raises(StateConflict): s.claim("t","w2")
    time.sleep(1.05)
    s=State(path); f2=s.claim("t","w2")
    assert f2>f
    with pytest.raises(StateConflict): s.heartbeat("t","w",f)
    with pytest.raises(StateConflict): s.candidate("t","w2",f2,"a"*40,{"V0":True})
    s.candidate("t","w2",f2,"a"*40,{"V0":True,"V1":True,"V2":True})
    with pytest.raises(StateConflict): s.review("t","w2","a"*40,True,"self")
    with pytest.raises(StateConflict): s.review("t","r","b"*40,True,"wrong SHA")
    s.review("t","r","a"*40,True,"reviewed")
    assert s.get("t")["status"]=="accepted"

def test_routing(tmp_path):
    s=State(tmp_path/"state.sqlite")
    for m in [Model(id="free",provider="p",context_window=8192,verified_free=True),Model(id="paid",provider="p",context_window=8192,quality=1),Model(id="local",provider="ollama",context_window=4096,local=True)]: s.put_model(m)
    assert {m.id for m in s.route("strict_free")}=={"free","local"}
    assert [m.id for m in s.route("local_only")]==["local"]
    s.cooldown("free",100)
    assert [m.id for m in s.route("strict_free")]==["local"]
    assert s.route("strict_free",solo="paid")==[]
    s.submit(contract(),"owner"); s.register(worker())
    fence=s.claim("t","w"); s.fail("t","w",fence,"quota")
    assert s.get("t")["attempts"]==0

def test_real_git_red_green(tmp_path):
    r=tmp_path/"repo"; r.mkdir()
    git(r,"init"); git(r,"config","user.email","test@example.invalid"); git(r,"config","user.name","Test")
    (r/"src").mkdir(); (r/"tests").mkdir()
    (r/"src"/"app.py").write_text("def answer(): return 0\n")
    t=r/"tests"/"test_app.py"
    t.write_text("import runpy\nfrom pathlib import Path\ndef test_answer(): assert runpy.run_path(str(Path(__file__).parents[1]/'src'/'app.py'))['answer']()==42\n")
    git(r,"add","."); git(r,"commit","-m","base")
    base=git(r,"rev-parse","HEAD")
    a=Acceptance(path="tests/test_app.py",sha256=hashlib.sha256(git(r,"show",base+":tests/test_app.py",binary=True)).hexdigest())
    c=contract(base_sha=base,acceptance=(a,))
    (r/"src"/"app.py").write_text("def answer(): return 42\n")
    git(r,"add","."); git(r,"commit","-m","candidate")
    head=git(r,"rev-parse","HEAD")
    result=verify(r,c,head)
    assert result["tests"]["red"]["exit"]==1 and result["tests"]["green"]["exit"]==0
    git(r,"reset","--hard",base)
    t.write_text("def test_fake(): pass\n")
    git(r,"add","."); git(r,"commit","-m","cheat")
    with pytest.raises(GateError): v0(r,c,git(r,"rev-parse","HEAD"))
