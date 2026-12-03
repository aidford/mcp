"""Owner approval boundary between an AI plan and an executable task."""
from __future__ import annotations
import json, hashlib, time
from pydantic import Field, field_validator
from .contracts import Frozen, relative
from .gates import git, GateError, safe_path, in_scope
from .state import StateConflict

class DraftTest(Frozen):
    path: str
    text: str = Field(min_length=1,max_length=30000)
    @field_validator("path")
    @classmethod
    def test_path(cls,v):
        v=relative(v)
        if not v.startswith("tests/") or not v.split("/")[-1].startswith("test_") or not v.endswith(".py"):
            raise ValueError("new acceptance tests must be tests/test_*.py")
        return v

class Proposal(Frozen):
    id: str=Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    project: str
    base_sha: str=Field(pattern=r"^[0-9a-f]{40,64}$")
    goal: str=Field(min_length=1,max_length=4000)
    scope: tuple[str,...]=Field(min_length=1,max_length=40)
    existing_tests: tuple[str,...]=()
    draft_tests: tuple[DraftTest,...]=Field(default=(),max_length=8)
    @field_validator("scope","existing_tests")
    @classmethod
    def paths(cls,v):return tuple(relative(p) for p in v)
    def digest(self):return hashlib.sha256(self.model_dump_json().encode()).hexdigest()

class Proposals:
    def __init__(self,w):
        self.w=w
        with w.state.tx() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS proposals(id TEXT PRIMARY KEY,digest TEXT NOT NULL,body TEXT NOT NULL,actor TEXT NOT NULL,status TEXT NOT NULL,at REAL NOT NULL)""")
    def create(self,id,goal,scope,existing_tests,draft_tests,actor):
        w=self.w
        p=Proposal(id=id,project=w.project,base_sha=git(w.repo,"rev-parse","HEAD"),goal=goal,scope=scope,existing_tests=existing_tests,draft_tests=draft_tests)
        tests=list(p.existing_tests)+[t.path for t in p.draft_tests]
        if not tests or len(set(tests))!=len(tests):raise ValueError("unique acceptance tests required")
        for t in tests:
            if in_scope(t,p.scope):raise ValueError("test in writable scope")
        for t in p.existing_tests:git(w.repo,"show",p.base_sha+":"+t,binary=True)
        for t in p.draft_tests:
            if safe_path(w.repo,t.path).exists():raise ValueError("draft may only add new test files")
        with w.state.tx() as c:
            old=c.execute("SELECT digest,status FROM proposals WHERE id=?",(p.id,)).fetchone()
            if old:
                if old["digest"]!=p.digest():raise StateConflict("proposal id is immutable")
                status=old["status"]
            else:
                c.execute("INSERT INTO proposals VALUES(?,?,?,?,?,?)",(p.id,p.digest(),p.model_dump_json(),actor,"pending",time.time()))
                w.state.event(c,"proposal",p.id,actor,{"digest":p.digest()})
                status="pending"
        return {"id":p.id,"digest":p.digest(),"status":status,"owner_action":"Review proposal locally; explicitly approve exact digest."}
    def get(self,id):
        with self.w.state.tx() as c:
            r=c.execute("SELECT * FROM proposals WHERE id=?",(id,)).fetchone()
            if not r:raise KeyError(id)
            return {**dict(r),"proposal":json.loads(r["body"])}
    def list(self):
        with self.w.state.tx() as c:
            return [{"id":r["id"],"digest":r["digest"],"status":r["status"],"goal":json.loads(r["body"])["goal"]} for r in c.execute("SELECT * FROM proposals ORDER BY at")]
    def approve(self,id,digest):
        w=self.w; row=self.get(id)
        p=Proposal.model_validate_json(row["body"])
        if digest!=p.digest() or row["status"]!="pending":raise StateConflict("stale or already decided proposal")
        if git(w.repo,"rev-parse","HEAD")!=p.base_sha or git(w.repo,"status","--porcelain"):
            raise GateError("owner checkout changed; create new proposal")
        # The explicit owner approval authorizes adding the exact draft tests.
        # No draft is executed here. Owner's tests become immutable on the new base.
        if p.draft_tests:
            written=[]
            try:
                for test in p.draft_tests:
                    path=safe_path(w.repo,test.path)
                    if path.exists():raise GateError("draft test already exists")
                    path.parent.mkdir(parents=True,exist_ok=True)
                    with path.open("x",encoding="utf8",newline="\n") as f:f.write(test.text)
                    written.append(path)
                git(w.repo,"add","--",*[t.path for t in p.draft_tests])
                git(w.repo,"-c","user.name=Aidford owner","-c","user.email=aidford@local.invalid","commit","-m",f"Approve acceptance tests for {id}")
            except Exception:
                # Do not reset unrelated changes or delete owner edits.
                raise GateError("test staging interrupted; inspect owner checkout before retrying")
        contract=w.contract(p.id,p.goal,p.scope,list(p.existing_tests)+[t.path for t in p.draft_tests])
        with w.state.tx() as c:
            c.execute("UPDATE proposals SET status='approved' WHERE id=?",(p.id,))
            w.state.event(c,"proposal_approved",p.id,"owner",{"contract":contract.digest()})
        return contract.model_dump()
