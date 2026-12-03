import time
import pytest
from aidford_core.contracts import SessionContract
from aidford_core.proposals import Proposals, DraftTest
from aidford_core.jobs import CandidateJobs
from aidford_core.state import StateConflict
from aidford_core.workspace import Workspace
from aidford_core.gates import git

def setup(tmp_path):
    r=tmp_path/"repo";r.mkdir()
    git(r,"init");git(r,"config","user.name","Fixture");git(r,"config","user.email","fixture@example.invalid")
    (r/"src").mkdir();(r/"src"/"app.py").write_text("def answer(): return 0\n")
    git(r,"add",".");git(r,"commit","-m","source")
    w=Workspace(r,"Demo",tmp_path/"data");w.init_notes()
    return r,w

def test_proposal_and_async_candidate(tmp_path):
    r,w=setup(tmp_path)
    proposals=Proposals(w)
    text="import runpy\nfrom pathlib import Path\ndef test_answer(): assert runpy.run_path(str(Path(__file__).parents[1]/'src'/'app.py'))['answer']()==42\n"
    proposal=proposals.create("fix","Return 42",["src"],[],[DraftTest(path="tests/test_app.py",text=text)],"chat")
    assert not (r/"tests").exists()
    assert w.state.list()==[]
    with pytest.raises(StateConflict):proposals.approve("fix","bad")
    c=proposals.approve("fix",proposal["digest"])
    assert proposals.get("fix")["status"]=="approved"
    assert (r/"tests"/"test_app.py").is_file()
    lease=w.claim("fix",SessionContract(id="worker",provider="fixture",project="Demo",role="worker"))
    f=lease["fence"]
    src=w.read_source("src/app.py","fix","worker",f)
    w.write_source("fix","worker",f,"src/app.py","def answer(): return 42\n",src["sha256"])
    jobs=CandidateJobs(w,"worker");j=jobs.start("fix",f)
    assert jobs.start("fix",f)["id"]==j["id"]
    for _ in range(120):
        status=jobs.status(j["id"])
        if status["status"] in {"done","failed"}:break
        time.sleep(.25)
    assert status["status"]=="done",status
    assert status["result"]["evidence"]["tests"]["red"]["exit"]==1
    assert status["result"]["evidence"]["tests"]["green"]["exit"]==0
    sha=status["result"]["candidate"]
    assert git(r,"rev-parse","HEAD")==c["base_sha"]
    w.review("fix",sha,"Independent fixture review")
    assert w.integrate("fix")==sha
    assert w.integrate("fix")==sha
    assert [e["kind"] for e in w.state.events()].count("integrated")==1
