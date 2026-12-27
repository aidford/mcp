from __future__ import annotations
import json
from pathlib import Path
from .contracts import TaskContract, Acceptance, SessionContract, relative, compile_context
from .memory import Memory
from .state import State, StateConflict
from .gates import git, safe_path, in_scope, validate_base, verify, promote, GateError, hash_bytes, protected

def allowed_source(path):
    p=relative(path)
    if any(x.casefold() in {"credentials","credentials.json","secrets","secrets.json","key.pem","id_rsa","id_ed25519"} or x.lower().endswith((".pem",".pfx",".p12",".key")) for x in p.split("/")):
        raise PermissionError("credential-like file")
    return p

class Workspace:
    """Local owner-selected repository. No access to other projects or arbitrary shell."""
    def __init__(self, repo, project, data):
        self.repo=Path(repo).resolve()
        self.data=Path(data).resolve()
        if not project or any(x in project for x in "/\\:") or project in {".",".."}: raise ValueError("project name")
        self.project=project
        if Path(git(self.repo,"rev-parse","--show-toplevel")).resolve()!=self.repo: raise ValueError("select repository root")
        if self.data.is_relative_to(self.repo) or self.repo.is_relative_to(self.data): raise ValueError("data directory must be separate from repository")
        self.data.mkdir(parents=True,exist_ok=True)
        identity=self.data/"workspace.json"
        expected={"repo":str(self.repo),"project":project}
        if identity.exists() and json.loads(identity.read_text(encoding="utf8"))!=expected: raise ValueError("workspace identity mismatch")
        if not identity.exists(): identity.write_text(json.dumps(expected,ensure_ascii=False),encoding="utf8")
        self.state=State(self.data/"state.sqlite")
        self.memory=Memory(self.data/"notes")
    def init_notes(self):
        layout=self.memory.layout
        for name,text in ((self.project+".md",f"# {self.project}\n\nOwner-selected Git repository."),(layout.state,f"# {layout.state[:-3]}\n"),(layout.decisions,f"# {layout.decisions[:-3]}\n"),("HANDOFF.md",layout.handoff_title)):
            n=layout.project(self.project)+name
            if not self.memory.path(n).exists(): self.memory.write(n,text,"create","owner",self.project)
        folder=self.memory.path(layout.folder(self.project)+"placeholder.md").parent
        folder.mkdir(parents=True,exist_ok=True)
        board=folder.parent/(layout.cards+".base")
        if not board.exists(): board.write_text(f"views:\n  - type: table\n    name: {layout.cards}\n    filters:\n      and:\n        - 'note.status != \"{layout.archive}\"'\n",encoding="utf8")
    def contract(self,id,goal,scope,tests,require_red=True,**kw):
        sha=git(self.repo,"rev-parse","HEAD")
        if git(self.repo,"status","--porcelain"): raise GateError("owner checkout must be clean")
        a=tuple(Acceptance(path=relative(t),sha256=hash_bytes(git(self.repo,"show",sha+":"+relative(t),binary=True))) for t in tests)
        c=TaskContract(id=id,project=self.project,base_sha=sha,goal=goal,scope=tuple(scope),acceptance=a,require_red=require_red,**kw)
        validate_base(self.repo,c)
        self.state.submit(c,"owner")
        return c
    def task(self,id):
        r=self.state.get(id); c=TaskContract.model_validate_json(r["contract"])
        if c.project!=self.project: raise PermissionError("wrong project")
        return c
    def list_files(self):
        return [allowed_source(p.decode()) for p in git(self.repo,"ls-files","-z",binary=True).split(bytes([0])) if p and self._visible(p.decode())]
    @staticmethod
    def _visible(p):
        try: allowed_source(p); return True
        except (ValueError,PermissionError): return False
    def read_source(self,path,id=None,actor=None,fence=None):
        p=allowed_source(path)
        if id is None:
            # Read a committed file only.
            b=git(self.repo,"show","HEAD:"+p,binary=True)
        else:
            self.check_lease(id,actor,fence)
            file=safe_path(self.worktree(id,fence),p)
            b=file.read_bytes()
        if len(b)>120000: raise ValueError("file too large; narrow request")
        return {"path":p,"text":b.decode("utf-8-sig"),"sha256":hash_bytes(b)}
    def check_lease(self,id,actor,fence):
        with self.state.tx() as c: return dict(self.state.lease(c,id,actor,fence))
    def worktree(self,id,fence):
        self.task(id)
        if not isinstance(fence,int) or fence<=0: raise ValueError("fence")
        return self.data/"worktrees"/f"{id}-{fence}"
    def claim(self,id,session,ttl=300):
        c=self.task(id); self.state.register(session)
        validate_base(self.repo,c)
        fence=self.state.claim(id,session.id,ttl)
        work=self.worktree(id,fence); work.parent.mkdir(parents=True,exist_ok=True)
        try:
            git(self.repo,"worktree","add","--detach",str(work),c.base_sha)
        except Exception:
            self.state.fail(id,session.id,fence,"network","worktree creation failed")
            raise
        return {"fence":fence,"contract":c.model_dump(),"worktree":str(work),"checkpoint":self.state.last_checkpoint(id)}
    def write_source(self,id,actor,fence,path,text,expected):
        self.check_lease(id,actor,fence); c=self.task(id)
        p=allowed_source(path)
        if not in_scope(p,c.scope) or any(a.path==p for a in c.acceptance) or protected(p):
            raise PermissionError("outside mutable source scope")
        file=safe_path(self.worktree(id,fence),p)
        old=hash_bytes(file.read_bytes()) if file.exists() else None
        if old!=expected: raise StateConflict("source revision changed")
        data=text.encode("utf8")
        if len(data)>120000: raise ValueError("file too large")
        file.parent.mkdir(parents=True,exist_ok=True)
        file.write_bytes(data)
        return {"path":p,"sha256":hash_bytes(data)}
    def context(self,id,actor,fence,paths,window):
        self.check_lease(id,actor,fence)
        c=self.task(id)
        snippets=[f"FILE {p}\n"+self.read_source(p,id,actor,fence)["text"] for p in paths[:20]]
        return compile_context(c,snippets,window)
    def submit(self,id,actor,fence):
        c=self.task(id); self.check_lease(id,actor,fence)
        work=self.worktree(id,fence)
        # Stage only explicit contract paths; gate verifies the resulting complete diff.
        git(work,"add","-A","--",*c.scope)
        if git(work,"status","--porcelain")=="": raise GateError("no changes")
        git(work,"-c","user.name=Aidford worker","-c","user.email=aidford@local.invalid","commit","-m",f"Aidford task {id}")
        sha=git(work,"rev-parse","HEAD")
        git(self.repo,"update-ref",f"refs/aidford/candidates/{id}/{fence}",sha)
        self.state.heartbeat(id,actor,fence,ttl=min(3600,max(300,c.timeout_seconds*2+120)))
        try:
            regression=("tests",) if (self.repo/"tests").is_dir() else ()
            evidence=verify(self.repo,c,sha,regression,require_red=c.require_red)
        except (GateError,TimeoutError) as e:
            self.state.fail(id,actor,fence,"quality",str(e))
            raise
        self.state.candidate(id,actor,fence,sha,evidence)
        return {"candidate":sha,"status":"review","evidence":evidence}
    def review(self,id,sha,reason,approve=True):
        actor="local-owner"
        self.state.register(SessionContract(id=actor,provider="local",project=self.project,role="owner"))
        self.state.review(id,actor,sha,approve,reason)
    def candidate_diff(self,id,offset=0,limit=60000):
        """The submitted change against its base, for a reviewer. Paged text, never executed."""
        if offset<0 or not 1<=limit<=60000: raise ValueError("invalid page")
        c=self.task(id); row=self.state.get(id)
        if not row["candidate"]: raise StateConflict("nothing submitted yet")
        text=git(self.repo,"diff","--no-color","--no-ext-diff","--no-textconv",c.base_sha,row["candidate"],binary=True).decode("utf-8",errors="replace")
        return {"task_id":id,"status":row["status"],"sha":row["candidate"],"goal":c.goal,"scope":c.scope,"evidence":json.loads(row["evidence"] or "{}"),
                "diff":text[offset:offset+limit],"total":len(text),"next_offset":min(len(text),offset+limit)}
    def integrate(self,id):
        row=self.state.get(id)
        if row["status"]!="accepted": raise StateConflict("independent review required")
        sha=row["candidate"]
        head=git(self.repo,"rev-parse","HEAD")
        if head!=sha:
            sha=promote(self.repo,self.task(id),sha)
        self.state.mark_integrated(id,sha)
        return sha
