"""Canonical Core memory adapter for owner-configured multi-project MCP.

No local write fallback. Operational job/checkpoint state remains in Workspace.
The authority file is owner-local configuration, not a second memory store.
"""
from __future__ import annotations
import hashlib,json,os,re,time
from pathlib import Path
from aidford_core.spaces import Principal,NoteRef
from aidford_core.memory import frontmatter,Conflict,version
from aidford_core.contracts import relative

P="\u041f\u0440\u043e\u0435\u043a\u0442\u044b/"
T="/\u0417\u0430\u0434\u0430\u0447\u0438/"
# Executor actions of a bot profile, as Core grants them.
BOT_ACTIONS=frozenset({"claim","heartbeat","release","plan","checkpoint","ask","submit","comment","move","block"})
# The owner's own Work key acting through MCP (MCP-111): card material, the plan and moves.
# Owner decisions (start, answer, verify, accept), lifecycle control, executor leases and
# destructive or structural changes stay with the owner in Projects.
OWNER_ACTIONS=frozenset({"edit","properties","comment","checklist_add","checklist_edit","checklist_toggle",
                         "link_add","link_remove","reorder","plan","move"})
class Authority:
    def __init__(self,policy_path,workspaces,registry=None,principal=None,core_only=False):
        # core_only: remote mode binds Core projects without local repositories (MCP-108).
        self.path=Path(policy_path);self.workspaces=workspaces;self.core_only=core_only
        self.policy=self._load()
        self.epoch=self.policy["epoch"]
        self.digest=self._digest(self.policy)
        self.remote=registry is None
        if registry is None:
            from aidford_core.remote import RemoteRegistry
            owner=Path(self.policy["owner_connection"])
            cfg=json.loads(owner.read_text(encoding="utf8"))
            binding=json.loads(Path(self.policy["owner_binding"]).read_text(encoding="utf8"))
            self.connection_id=self._connection(cfg["endpoint"],binding["owner"])
            if self.connection_id!=self.policy["connection_id"]:raise PermissionError("Core authority endpoint or principal changed")
            expected=self.policy["server_authority"]
            self.endpoint=cfg["endpoint"]
            self.r=RemoteRegistry(cfg["endpoint"],cfg["owner"]).pin_authority(expected)
            profiles=self.policy.get("work_profiles")
            if not isinstance(profiles,dict) or not {"reader","actors"}<=set(profiles) or set(profiles)-{"reader","actors","planner"} or not isinstance(profiles["actors"],dict) or not isinstance(profiles["reader"],str):
                raise PermissionError("canonical Work profiles required; no raw task fallback")
            for name in profiles["actors"]:self.work_identity(name)
            if "planner" in profiles:self._planner()
            self.p=Principal(subject=binding["owner"])
        else:
            self.r=registry;self.p=principal;self.connection_id=None
        self._validate()
    @classmethod
    def for_core(cls,policy_path,registry=None,principal=None):
        """Remote mode: projects are {space, path}; there is no repository to bind."""
        from types import SimpleNamespace
        projects=json.loads(Path(policy_path).read_text(encoding="utf8")).get("projects")
        if not isinstance(projects,dict) or not projects:raise ValueError("invalid canonical authority policy")
        return cls(policy_path,{k:SimpleNamespace(project=k) for k in projects},registry,principal,core_only=True)
    @staticmethod
    def _digest(v):return hashlib.sha256(json.dumps(v,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    @staticmethod
    def _connection(url,subject):return Authority._digest([url.rstrip("/"),subject])
    def _load(self):
        x=json.loads(self.path.read_text(encoding="utf8"))
        if x.get("schema")!=1 or not isinstance(x.get("epoch"),str) or not x["epoch"] or not isinstance(x.get("projects"),dict):raise ValueError("invalid canonical authority policy")
        return x
    def _validate(self):
        if set(self.policy["projects"])!=set(self.workspaces):raise PermissionError("incomplete project bindings")
        identities=set()
        for key,row in self.policy["projects"].items():
            if self.core_only:
                if set(row)!={"space","path"}:raise PermissionError("core-only project binding is {space, path}")
            elif set(row)!={"space","path","repo"} or Path(row["repo"]).resolve()!=Path(self.workspaces[key].repo).resolve():raise PermissionError("repository identity mismatch")
            path=row["path"]
            if not path.startswith(P) or len(path.split("/"))!=2 or relative(path)!=path:raise PermissionError("project path")
            ident=(row["space"],path)
            if ident in identities:raise PermissionError("duplicate project authority")
            identities.add(ident)
    def check(self,project):
        if self._digest(self._load())!=self.digest:raise PermissionError("authority changed; reconnect MCP")
        if self.connection_id is not None:
            cfg=json.loads(Path(self.policy["owner_connection"]).read_text(encoding="utf8"))
            binding=json.loads(Path(self.policy["owner_binding"]).read_text(encoding="utf8"))
            if self._connection(cfg["endpoint"],binding["owner"])!=self.connection_id:raise PermissionError("authority connection changed; reconnect")
        if project not in self.workspaces:raise PermissionError("explicit known project required")
        row=self.policy["projects"][project]
        if not self.core_only and Path(row["repo"]).resolve()!=Path(self.workspaces[project].repo).resolve():raise PermissionError("repository identity changed")
        return row
    def binding(self,project):
        row=self.check(project)
        return {"authority_epoch":self.epoch,"registry_id":self.policy.get("server_authority",{}).get("registry_id"),"space":row["space"],"path":row["path"],"source":"Core","project":project}
    def ref(self,project,path):
        row=self.check(project)
        if not isinstance(path,str) or relative(path)!=path or not path.startswith(row["path"]+"/"):raise PermissionError("outside canonical project")
        return NoteRef(space_id=row["space"],path=path)
    def resolve(self,path):
        matches=[p for p,row in self.policy["projects"].items() if isinstance(path,str) and path.startswith(row["path"]+"/")]
        if len(matches)!=1:raise PermissionError("explicit canonical project path required")
        return matches[0]
    def read(self,project,path,section=None):
        n=self.r.read(self.p,self.ref(project,path))
        text=n["text"]
        if section:
            lines=text.splitlines();start=None;level=0
            for i,line in enumerate(lines):
                m=re.match(r"^(#{1,6}) (.+)",line)
                if not m:continue
                if start is not None and len(m[1])<=level:text="\n".join(lines[start:i]);break
                if start is None and section.casefold() in m[2].casefold():start=i;level=len(m[1])
            else:text="\n".join(lines[start:]) if start is not None else ""
        return {"path":path,"text":text,"version":n["version"]}
    def _notes(self,project,cards_only=False):
        row=self.check(project);sid=row["space"];prefix=row["path"]+"/"
        if cards_only and hasattr(self.r,"project_snapshot"):
            snap=self.r.project_snapshot(self.p,sid,row["path"])
            if snap is not None:
                if not isinstance(snap,dict) or snap.get("more") or snap.get("next_cursor"):raise ValueError("incomplete Core snapshot")
                notes=snap["notes"]
                if any(n["ref"]["space_id"]!=sid or not n["ref"]["path"].startswith(prefix) for n in notes):raise PermissionError("snapshot scope")
                return notes
        if not cards_only and hasattr(self.r,"call"):
            try:
                return self.r.call("project_notes",space_id=sid,path=row["path"])
            except ValueError:
                # Fallback is remote Core, never local writable memory.
                pass
        return [n for n in self.r.notes(self.p,sid) if n["ref"]["path"].startswith(prefix)]
    def tasks(self,project):
        row=self.check(project)
        if self.remote:
            from aidford_core.work.engine import LEGACY
            cards=self.tracker(project).cards(row["space"],row["path"])
            result=[]
            for c in cards:
                props={k:v for k,v in c.items() if k not in ("space","path","version","description")}
                props["status"]={v:k for k,v in LEGACY.items()}.get(c["status"],c["status"])
                result.append({"path":c["path"],"title":c["title"],"properties":props,"version":c["version"]})
            return result
        prefix=row["path"]+T
        out=[]
        for n in self._notes(project,True):
            path=n["ref"]["path"]
            if not path.startswith(prefix) or "/" in path[len(prefix):]:continue
            if "text" not in n:n=self.read(project,path)
            props,_=frontmatter(n["text"])
            out.append({"path":path,"title":props.get("title",Path(path).stem),"properties":props,"version":n["version"]})
        return sorted(out,key=lambda x:(str(x["properties"].get("status","")),str(x["path"])))
    def list(self,project):return [{"path":n["ref"]["path"],"version":n["version"]} for n in self._notes(project)]
    def brief(self,project):
        row=self.check(project);name=row["path"].rsplit("/",1)[1];out={}
        for leaf in (name+".md","\u0421\u043e\u0441\u0442\u043e\u044f\u043d\u0438\u0435.md","HANDOFF.md"):
            try:out[leaf]=self.read(project,row["path"]+"/"+leaf)["text"][-4000:]
            except FileNotFoundError:pass
        return out
    def search(self,project,query,limit=20):
        self.check(project)
        if not query.strip():return []
        out=[];terms=query.casefold().split()
        for row in self._notes(project):
            path=row["ref"]["path"];n=row if "text" in row else self.read(project,path)
            body=n["text"];fold=body.casefold()
            if all(t in fold or t in path.casefold() for t in terms):
                i=max(0,fold.find(terms[0])-80);out.append({"path":path,"excerpt":body[i:i+250]})
                if len(out)>=limit:break
        return out
    def write(self,project,path,text,mode,expected=None,signer=None):
        ref=self.ref(project,path)
        # Cards are exclusively managed by the same Projects FSM.
        if T in path:raise PermissionError("use aidford_card; direct task edits forbidden")
        if signer is not None:
            from .privacy import guard
            guard(text,path)
            text=unsigned(text).rstrip("\n")+"\n\n"+signature(signer)
        journal=ref.path.rsplit("/",1)[1].casefold() in {"\u0440\u0435\u0448\u0435\u043d\u0438\u044f.md","handoff.md"}
        if journal and mode=="replace":raise PermissionError("use journal append")
        if mode=="append" and journal:
            old=self.read(project,path)
            if expected is not None and expected!=old["version"]:raise Conflict("stale note")
            return self.r.write(self.p,ref,text,"append",old["version"])
        if mode=="append":
            old=self.read(project,path)
            if expected is not None and expected!=old["version"]:raise Conflict("stale note")
            text=old["text"]+"\n\n"+text;mode="replace";expected=old["version"]
        if mode=="replace" and not expected:raise Conflict("expected version required")
        # Preserve append-only decision and handoff journals through Core's append API.
        n=self.r.write(self.p,ref,text,mode,expected)
        return {"path":path,"version":n["version"],"text":n["text"]}
    def handoff(self,project,text,signer=None):
        row=self.check(project);ref=self.ref(project,row["path"]+"/HANDOFF.md")
        if signer is not None:
            from .privacy import guard
            guard(text)
            # One dated, signed entry per handoff, as the JARVIS journal had (MCP-109).
            text="## "+stamp()+" — "+signer+"\n\n"+text.strip()
        try:n=self.r.read(self.p,ref)
        except FileNotFoundError:return self.r.write(self.p,ref,text,"create")
        # Core append journal is serialized by Core. Never retry uncertain writes.
        return self.r.write(self.p,ref,text,"append",n["version"])
    def last_handoff(self,project,limit=3000):
        row=self.check(project)
        try:text=self.read(project,row["path"]+"/HANDOFF.md")["text"]
        except FileNotFoundError:return None
        entries=re.split(r"(?m)^(?=## )",text)
        last=entries[-1].strip()
        return last if len(last)<=limit else last[:limit]+"\n[truncated; read HANDOFF.md]"
    def rules_path(self):
        """The owner's rules note for every AI; policy key rules_note, default in the Aidford project."""
        path=self.policy.get("rules_note",P+"Aidford/Правила.md")
        return path if isinstance(path,str) else None
    def rules(self,limit=12000):
        path=self.rules_path()
        try:project=self.resolve(path)
        except PermissionError:return {"path":path,"error":"rules note is outside the bound projects"}
        try:text=self.read(project,path)["text"]
        except FileNotFoundError:return {"path":path,"error":"rules note not found"}
        return {"path":path,"text":text if len(text)<=limit else text[:limit]+"\n[truncated; read the note]"}
    def changes(self,project,since):
        """One page of Core's change journal for the project's space, filtered to the project."""
        row=self.check(project);prefix=row["path"]+"/"
        if not isinstance(since,int) or since<0:raise ValueError("invalid cursor")
        page=self.r.changes(self.p,row["space"],since) if hasattr(self.r,"changes") else self.r.call("changes",space_id=row["space"],since=since)
        events=[{k:e.get(k) for k in ("seq","path","actor","at","revision")} for e in page["events"] if str(e.get("path","")).startswith(prefix)]
        return {"events":events,"next_since":page["next_since"],"possibly_more":page["possibly_more"]}
    def latest_change(self,project):
        """Newest sequence number of the space journal (exponential, then binary search; Core lists forward only)."""
        row=self.check(project)
        def after(x):
            page=self.r.changes(self.p,row["space"],x) if hasattr(self.r,"changes") else self.r.call("changes",space_id=row["space"],since=x)
            return page["events"]
        low,high=0,1
        while after(high):
            low,high=high,high*2
            if high>1<<40:raise ValueError("change journal too long")
        # Invariant: something exists after low, nothing after high.
        if not after(low):return low
        while high-low>1:
            mid=(low+high)//2
            if after(mid):low=mid
            else:high=mid
        return high
    def tracker(self,project,actor=None):
        self.check(project)
        from aidford_core.work import Tracker
        if not self.remote:return Tracker(self.r,self.p)
        from aidford_core.remote import RemoteRegistry
        profiles=self.policy["work_profiles"]
        path=profiles["reader"] if actor is None else self.work_identity(actor)[0]
        if not isinstance(path,str) or not path:raise PermissionError("no approved Work identity for this executor")
        # Profile is created by the owner/authorized administrator. Never derive
        # privilege from a chat-supplied actor or fall back to the memory token.
        cfg=json.loads(Path(path).read_text(encoding="utf8"))
        if set(cfg)!={"endpoint","credential"} or cfg["endpoint"].rstrip("/")!=self.endpoint.rstrip("/"):
            raise PermissionError("Work endpoint mismatch")
        remote=RemoteRegistry(cfg["endpoint"],cfg["credential"]).pin_authority(self.policy["server_authority"])
        return Tracker(remote,self.p)
    def work_identity(self,actor):
        """(profile path, Work role) of an approved actor. A plain path is a bot executor profile;
        {"profile", "role": "human"} is the owner's own Work key acting as the owner (MCP-111)."""
        entry=((self.policy.get("work_profiles") or {}).get("actors") or {}).get(actor)
        if isinstance(entry,str) and entry:return entry,"bot"
        if isinstance(entry,dict) and set(entry)=={"profile","role"} and entry["role"] in ("bot","human") \
           and isinstance(entry["profile"],str) and entry["profile"]:
            return entry["profile"],entry["role"]
        raise PermissionError("no approved Work identity for this executor")
    def _planner(self):
        """Planner profile: a planner-role key, or the owner's human key limited to the planner surface."""
        config=self.policy["work_profiles"].get("planner")
        role=config.get("role","planner") if isinstance(config,dict) else None
        if not isinstance(config,dict) or set(config)-{"role"}!={"actor","profile"} or not config["actor"] \
           or role not in ("planner","human") or not isinstance(config["profile"],str):
            raise PermissionError("no approved card planner")
        return config,role
    def planning_call(self,project,operation,command_id,path=None,version=None,action=None,data=None):
        """Draft task material through the planner profile, never the memory identity."""
        row=self.check(project)
        if not self.remote:raise PermissionError("remote scoped planner required")
        config,role=self._planner()
        if not command_id:raise ValueError("stable command ID required")
        from aidford_core.remote import RemoteRegistry
        cfg=json.loads(Path(config["profile"]).read_text(encoding="utf8"))
        if set(cfg)!={"endpoint","credential"} or cfg["endpoint"].rstrip("/")!=self.endpoint.rstrip("/"):
            raise PermissionError("planner endpoint mismatch")
        remote=RemoteRegistry(cfg["endpoint"],cfg["credential"]).pin_authority(self.policy["server_authority"])
        args=dict(command_id=command_id,expected_role=role,expected_actor=config["actor"],data=data or {})
        # Core holds a planner key to drafts and the planner surface. It grants a human key more,
        # so an owner key planning through MCP is held to the same rules here (MCP-111).
        if operation=="create":
            if path is not None or version is not None or action is not None:raise ValueError("creation arguments")
            if role=="human" and "status" in args["data"]:raise PermissionError("planner may create drafts only")
            return remote.work_call("create",row["space"],row["path"],**args)
        if operation=="command":
            if not version or not action:raise ValueError("version and action required")
            ref=self.ref(project,path)
            if role=="human":
                from aidford_core.work.planning import validate
                card=self.card(project,path);validate(card,action,args["data"]);self._not_leased(card,config["actor"])
            return remote.work_call("command",ref.space_id,ref.path,expected=version,action=action,**args)
        raise ValueError("unknown planner operation")

    def card(self,project,path):
        ref=self.ref(project,path);t=self.tracker(project);c=t.get(ref.space_id,ref.path)
        return c
    def command(self,project,path,expected,action,data,actor,command_id):
        ref=self.ref(project,path);t=self.tracker(project,actor)
        role=self.work_identity(actor)[1] if self.remote else "bot"
        if role=="bot" and action not in BOT_ACTIONS:raise PermissionError("executor action")
        if role=="human":
            if action not in OWNER_ACTIONS:raise PermissionError("this card action stays with the owner in Projects")
            # A human key needs no lease and would break a running executor's: wait for its release.
            self._not_leased(t.get(ref.space_id,ref.path),actor)
        return t.command(ref.space_id,ref.path,expected,action,data,role,command_id,actor)
    @staticmethod
    def _not_leased(card,actor):
        lease=(card or {}).get("lease") or {}
        if lease.get("expires",0)>time.time() and lease.get("actor")!=actor:
            raise PermissionError(f"card is leased by {lease.get('actor')} until {time.strftime('%H:%M UTC',time.gmtime(lease['expires']))}; act after the lease ends")
    def executor_card(self,project,path,actor):
        ref=self.ref(project,path)
        if not self.remote:return self.card(project,path)
        if self.work_identity(actor)[1]!="bot":raise PermissionError("execution jobs need a bot executor profile")
        t=self.tracker(project,actor)
        return t.r.work_call("get",ref.space_id,ref.path,expected_role="bot",expected_actor=actor)
    def job_binding(self,project,path,expected,actor):
        c=self.executor_card(project,path,actor)
        ready=self.tracker(project,actor).readiness(c["space"],path)
        if not ready["dependencies_ready"]:raise PermissionError("canonical dependency no longer accepted")
        if ready["version"]!=c["version"]:raise Conflict("card changed during dependency check")
        if c["version"]!=expected:raise Conflict("stale card")
        lease=c.get("lease") or {}
        if c["mode"]!="bot" or c["execution"]!="running" or lease.get("actor")!=actor or lease.get("role")!="bot" or lease.get("expires",0)<=time.time():raise PermissionError("active canonical executor lease required")
        return {**self.binding(project),"card_path":path,"card_id":c["id"],"card_version":expected,"actor":actor,"lease_id":lease.get("id"),"policy_digest":self.digest}

def stamp():
    return time.strftime("%Y-%m-%d %H:%M UTC",time.gmtime())

_SIGNED=re.compile(r"(?:\A|\n)[ \t]*_\u2014 [^\n]*?, \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC_\s*\Z")

def unsigned(text):
    """Text without its trailing signature lines, so a replace-write ends with exactly one."""
    while True:
        cut=_SIGNED.sub("",text)
        if cut==text:return text
        text=cut

def signature(signer):
    return "_— "+signer+", "+stamp()+"_"

def from_gateway(gateway,registry):
    """Authority is opt-in for standalone; the deployed owner wrapper requires it."""
    required=os.environ.get("AIDFORD_REQUIRE_CANONICAL_MEMORY")=="1"
    explicit=os.environ.get("AIDFORD_MEMORY_AUTHORITY")
    path=Path(explicit) if explicit else (Path(registry).parent/"canonical-memory-authority.json" if registry else None)
    if path is not None and path.is_file():return Authority(path,gateway.workspaces)
    if required or explicit:raise PermissionError("canonical authority unavailable; no local fallback")
    return None

def validate_worker_binding(binding,repo):
    """Recheck trusted host policy and the live lease; never read a local card replica."""
    from types import SimpleNamespace
    # Use exactly the owner-configured authority on every platform.
    explicit=os.environ.get("AIDFORD_MEMORY_AUTHORITY")
    if explicit:path=Path(explicit)
    elif os.name=="nt" and os.environ.get("LOCALAPPDATA"):
        path=Path(os.environ["LOCALAPPDATA"])/"Aidford"/"mcp-0.3.0"/"canonical-memory-authority.json"
    else:raise PermissionError("canonical worker authority not configured")
    policy=json.loads(path.read_text(encoding="utf8"))
    ws={k:SimpleNamespace(repo=v["repo"]) for k,v in policy["projects"].items()}
    a=Authority(path,ws)
    if a.digest!=binding["policy_digest"] or Path(repo).resolve()!=Path(a.check(binding["project"])["repo"]).resolve():raise PermissionError("stale authority or repository")
    c=a.executor_card(binding["project"],binding["card_path"],binding["actor"]);lease=c.get("lease") or {}
    ready=a.tracker(binding["project"],binding["actor"]).readiness(c["space"],c["path"])
    if not ready["dependencies_ready"]:raise PermissionError("canonical dependency no longer accepted")
    if ready["version"]!=c["version"]:raise Conflict("card changed during dependency check")
    if c["id"]!=binding["card_id"] or c["execution"]!="running" or lease.get("actor")!=binding["actor"] or not binding.get("lease_id") or lease.get("id")!=binding["lease_id"] or lease.get("expires",0)<=time.time():raise PermissionError("executor lease revoked or expired")
