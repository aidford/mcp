import hashlib, time, json
from aidford_core.workspace import Workspace
from aidford_core.contracts import SessionContract
from aidford_core.dna import ProjectIndex
from aidford_core.gates import git
from aidford_core.state import StateConflict
import pytest

def repo_fixture(tmp_path):
    r=tmp_path/"repo"; r.mkdir(); git(r,"init")
    git(r,"config","user.name","Fixture"); git(r,"config","user.email","test@example.invalid")
    (r/"src").mkdir(); (r/"tests").mkdir()
    (r/"src"/"app.py").write_text("def calculate(): return 0\n")
    (r/"src"/"consumer.py").write_text("from app import calculate\n")
    (r/"tests"/"test_app.py").write_text("def test_fixture(): assert False\n")
    git(r,"add","."); git(r,"commit","-m","base")
    w=Workspace(r,"Demo",tmp_path/"data"); w.init_notes()
    return r,w

def test_index_incremental_and_stale(tmp_path):
    r,w=repo_fixture(tmp_path); index=ProjectIndex(w)
    first=index.refresh()
    assert first["added"]==3 and index.status()["fresh"]
    hits=index.search("calculate")
    assert any(x["path"]=="src/app.py" and x["facts"]["symbols"][0]["name"]=="calculate" for x in hits)
    assert index.impact("src/app.py")["candidates"][0]["path"]=="src/consumer.py"
    git(r,"mv","src/app.py","src/math.py")
    (r/"src"/"consumer.py").write_text("from math import calculate\n")
    git(r,"add",".");git(r,"commit","-m","rename")
    assert not index.status()["fresh"]
    assert index.search("calculate")[0]["fresh"] is False
    next=index.refresh()
    assert next["added"]==1 and next["removed"]==1 and next["updated"]==1 and next["unchanged"]==1
    assert index.impact("src/math.py")["candidates"][0]["path"]=="src/consumer.py"
    assert index.refresh()["unchanged"]==3

def test_external_memory_and_graph(tmp_path):
    _,w=repo_fixture(tmp_path); m=w.memory
    n="Проекты/Demo/Состояние.md"
    before=m.changes()[-1]["seq"]
    p=m.path(n); p.write_text("External [[Decision]]",encoding="utf8")
    changes=m.changes(before)
    assert len(changes)==1 and changes[0]["actor"]=="external"
    assert m.graph("Demo")[0]=={"source":n,"target":"Decision"}
    assert m.search("External")[0]["path"]==n
    assert m.changes(changes[0]["seq"])==[]
    card=m.task_add("Demo","Card","work","a")
    newer=m.task_set(card["path"],"tags",["bug"],"a","Demo",card["version"])
    assert m.tasks("Demo")[0]["properties"]["tags"]==["bug"]

def test_checkpoint_recovery_and_pause(tmp_path):
    r,w=repo_fixture(tmp_path)
    c=w.contract("t","Fix",["src"],["tests/test_app.py"])
    worker=SessionContract(id="a",provider="fixture",project="Demo",role="worker")
    w.state.register(worker)
    fence=w.state.claim("t","a",ttl=1)
    w.state.checkpoint("t","a",fence,"Inspected handler",["src/app.py"])
    time.sleep(1.05)
    assert w.state.recover_expired()==["t"]
    assert w.state.get("t")["attempts"]==0
    assert w.state.dispatchable(c.base_sha)==["t"]
    assert w.state.dispatchable("f"*40)==[]
    with pytest.raises(StateConflict):w.state.checkpoint("t","a",fence,"stale")
    w.state.register(SessionContract(id="b",provider="fixture2",project="Demo",role="worker"))
    lease=w.claim("t",SessionContract(id="b",provider="fixture2",project="Demo",role="worker"))
    assert lease["checkpoint"]["body"]["summary"]=="Inspected handler"
    assert lease["fence"]>fence
    w.state.set_paused(True); assert w.state.paused()
    w.state.set_paused(False); assert not w.state.paused()
