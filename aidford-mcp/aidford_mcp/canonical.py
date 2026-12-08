"""Canonical Core memory adapter for owner-configured multi-project MCP.

No local write fallback. Operational job/checkpoint state remains in Workspace.
The authority file is owner-local configuration, not a second memory store.
"""
from __future__ import annotations
import hashlib,json,os,re,threading,time
from pathlib import Path
from aidford_core.spaces import Principal,NoteRef,HIDDEN
from aidford_core.memory import frontmatter,Conflict,version
from aidford_core.contracts import relative

P="\u041f\u0440\u043e\u0435\u043a\u0442\u044b/"
T="/\u0417\u0430\u0434\u0430\u0447\u0438/"
# Executor actions of a bot profile, as Core grants them.
BOT_ACTIONS=frozenset({"claim","heartbeat","release","plan","checkpoint","ask","submit","comment","move","block"})
# MCP-114: the owner's own Work key has the owner's whole Work surface, as in Projects; Core decides every action.
# It still waits for another actor's live lease (a change would break it), except for the actions that stop that
# executor on purpose.
STOPS=frozenset({"pause","cancel"})
# Projects found in Core's Work catalog (MCP-114): how long a list is reused, and how often an unknown name may
# read it again.
FRESH=60
RETRY=5
SPACE=re.compile(r"[0-9a-f]{8,64}\Z")
# The owner's common inbox (MCP-114): a project of this title in its own Core space, created on first use.
INBOX="Входящие"
INBOX_COMMAND="aidford-mcp-common-inbox"
NOTES_ELSEWHERE=("this project's notes live in its own Core space, which this server's memory key does not reach; "
                 "its cards work (aidford_cards, aidford_card)")
# MCP-115: the owner's whole vault, the memory key's home space, as one more project name for aidford_memory. It holds
# the notes outside projects («Знания/…» and every other folder); project notes stay with their project.
VAULT="vault"
VAULT_MEANING=("the owner's notes outside projects (for example «Знания/…»): aidford_memory read, search and write; "
               "project notes go through their project")
VAULT_ONLY=("project 'vault' (the owner's notes outside projects) takes only aidford_memory read, search and write; "
            "listing the whole vault is too heavy, find notes with search. Brief, handoff, cards and the change feed "
            "need a project from aidford_projects")
# Closed to AI in every operation: Core's hidden top-level system folders and the owner's keys; a «Ключница» folder
# (or note) anywhere, as Core's vault API closes it.
CLOSED_TOP=frozenset({"system","ключи","ключница",*HIDDEN})
CLOSED_ANY=frozenset({"ключница"})
CLOSED="closed to AI: System, Ключница and Ключи are not served"
# Core's full-text search answers at most this many hits; project notes and closed folders are then left out.
SEARCH_HITS=50
# Core's vault API (PRJ-123, /v1/vault) answers up to 100 hits, the most it allows.
VAULT_HITS=100
def closed(path):
    """Whether a vault path is in a folder closed to AI (System, Ключница, Ключи)."""
    parts=[x.casefold() for x in path.split("/")]
    stem=lambda x:x[:-3] if x.endswith(".md") else x
    return stem(parts[0]) in CLOSED_TOP or any(stem(x) in CLOSED_ANY for x in parts)
def vault_refusal(path):
    """Why project 'vault' does not serve this path: None, "project" for a project's note, or the reason."""
    try:safe=isinstance(path,str) and bool(path) and relative(path)==path
    except ValueError:safe=False
    if not safe:return "project 'vault' needs a relative note path, for example «Знания/<folder>/<note>.md»"
    if path.split("/",1)[0].casefold()==P[:-1].casefold():return "project"
    return CLOSED if closed(path) else None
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
        # MCP-114: in core-only mode the projects are the policy's own plus what Core's Work catalog lists for the
        # reader key, so a project created in Projects or here is served without a policy edit or restart.
        discover=self.policy.get("discover",True)
        # Folders never served from the catalog, in any space (for example projects only the owner's own hardware
        # may process). Policy projects are explicit and stay.
        exclude=self.policy.get("exclude",[])
        if type(discover) is not bool or not isinstance(exclude,list) or not all(
           isinstance(x,str) and x.startswith(P) and len(x.split("/"))==2 and x[len(P):] for x in exclude):
            raise ValueError("invalid canonical authority policy")
        self.discover=core_only and discover
        self.exclude=frozenset(x.casefold() for x in exclude)
        self._found={};self._found_at=None;self._found_error=None;self._memory_at=None;self._memory_spaces=set()
        self._lock=threading.Lock()
    @classmethod
    def for_core(cls,policy_path,registry=None,principal=None):
        """Remote mode: projects are {space, path}; there is no repository to bind. The policy may list none and
        leave every project to Core's Work catalog."""
        from types import SimpleNamespace
        projects=json.loads(Path(policy_path).read_text(encoding="utf8")).get("projects")
        if not isinstance(projects,dict):raise ValueError("invalid canonical authority policy")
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
        if VAULT in self.policy["projects"]:raise PermissionError("project name 'vault' is reserved for the owner's vault")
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
    def _fresh(self):
        if self._digest(self._load())!=self.digest:raise PermissionError("authority changed; reconnect MCP")
        if self.connection_id is not None:
            cfg=json.loads(Path(self.policy["owner_connection"]).read_text(encoding="utf8"))
            binding=json.loads(Path(self.policy["owner_binding"]).read_text(encoding="utf8"))
            if self._connection(cfg["endpoint"],binding["owner"])!=self.connection_id:raise PermissionError("authority connection changed; reconnect")
    def check(self,project):
        self._fresh()
        if not isinstance(project,str):raise PermissionError("explicit known project required")
        if project==VAULT:raise PermissionError(VAULT_ONLY)
        if project not in self.workspaces:return self._found_row(project)
        row=self.policy["projects"][project]
        if not self.core_only and Path(row["repo"]).resolve()!=Path(self.workspaces[project].repo).resolve():raise PermissionError("repository identity changed")
        return row
    def _found_row(self,project):
        """A project of Core's Work catalog; an unknown name reads the catalog again, at most every RETRY seconds."""
        if self.discover:
            row=self._found.get(project)
            if row is None:
                self._refresh(RETRY);row=self._found.get(project)
            if row is not None:return {"space":row["space"],"path":row["path"]}
        raise PermissionError("explicit known project required")
    def projects(self):
        """Name -> {space, path, title, source} of every project this server serves: the policy's own, then the Work
        catalog of the reader key (MCP-114), refreshed every FRESH seconds."""
        out={k:{"space":v["space"],"path":v["path"],"title":v["path"][len(P):],"source":"policy"}
             for k,v in self.policy["projects"].items()}
        if self.discover:
            self._refresh(FRESH)
            out.update({k:{**v,"source":"core"} for k,v in self._found.items()})
        return out
    def _refresh(self,age):
        with self._lock:
            if self._found_at is not None and time.monotonic()-self._found_at<age:return
            self._found_at=time.monotonic()
        try:rows=self.work().catalog()
        except (PermissionError,ValueError,FileNotFoundError,RuntimeError,OSError,Conflict) as e:
            # Keep the last good list; Core still checks every call. Policy projects never depend on it.
            self._found_error=type(e).__name__+": "+str(e)[:200]
            return
        found=self._name(rows if isinstance(rows,list) else [])
        with self._lock:self._found=found;self._found_error=None
    def _name(self,rows):
        """Names for catalog projects: the folder name, or with its space ID when that name is taken or repeats."""
        static={(v["space"],v["path"]) for v in self.policy["projects"].values()}
        seen={};count={}
        for r in rows:
            if not isinstance(r,dict) or not isinstance(r.get("space"),str) or not SPACE.fullmatch(r["space"]):continue
            path=r.get("path")
            if not isinstance(path,str) or not path.startswith(P) or len(path.split("/"))!=2 or relative(path)!=path:continue
            if path.casefold() in self.exclude or (r["space"],path) in static or (r["space"],path) in seen:continue
            title=r.get("title") if isinstance(r.get("title"),str) and r["title"].strip() else path[len(P):]
            seen[(r["space"],path)]={"space":r["space"],"path":path,"title":title[:200]}
            count[path]=count.get(path,0)+1
        taken=set(self.policy["projects"])|{VAULT};out={}
        for (space,path),row in sorted(seen.items(),key=lambda x:(x[0][1],x[0][0])):
            base=path[len(P):]
            name=base if count[path]==1 and base not in taken else base+" · "+space[:8]
            if name not in taken and name not in out:out[name]=row
        return out
    def name_of(self,space,path):
        """The name this server gives the project at (space, path), or None."""
        for k,v in self.projects().items():
            if v["space"]==space and v["path"]==path:return k
        return None
    def discovery(self):
        """What aidford_projects and remote check report about the Core catalog."""
        return {"enabled":self.discover,"error":self._found_error}
    def notes_reachable(self,project):
        """Notes go through the memory key, which reaches a fixed set of spaces; Work reaches owned project spaces too."""
        space=self.check(project)["space"]
        if any(v["space"]==space for v in self.policy["projects"].values()):return True
        with self._lock:fresh=self._memory_at is not None and time.monotonic()-self._memory_at<FRESH
        if not fresh:
            try:spaces={s.id for s in self.r.list(self.p)}
            except (PermissionError,ValueError,FileNotFoundError,OSError):spaces=set()
            with self._lock:self._memory_spaces=spaces;self._memory_at=time.monotonic()
        return space in self._memory_spaces
    def _notes_scope(self,project):
        if project not in self.workspaces and not self.notes_reachable(project):raise PermissionError(NOTES_ELSEWHERE)
    def vault(self):
        """The space of project 'vault' (MCP-115): the memory key's home space."""
        self._fresh()
        home=self.home()
        if home is None:
            raise PermissionError("project 'vault' is unavailable: this server has no single home space "
                                  "(set home_space in the policy)")
        return home
    def vault_entry(self):
        """What aidford_projects says about project 'vault': its meaning, or why it is unavailable."""
        try:self.vault()
        except PermissionError as e:return {"available":False,"meaning":str(e)}
        return {"available":True,"meaning":VAULT_MEANING}
    def vault_ref(self,path):
        """A note of the owner's vault outside projects; closed folders are refused."""
        home=self.vault();why=vault_refusal(path)
        if why=="project":
            name=self.name_of(home,P+path.split("/")[1]) if path.count("/")>=2 else None
            raise PermissionError("project notes go through their project: "+(f"use project {name!r}" if name else
                                  "pick it in aidford_projects"))
        if why:raise PermissionError(why)
        return NoteRef(space_id=home,path=path)
    def binding(self,project):
        if project==VAULT:
            return {"authority_epoch":self.epoch,"registry_id":self.policy.get("server_authority",{}).get("registry_id"),
                    "space":self.vault(),"path":"","source":"Core","project":VAULT}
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
    def home(self):
        """The memory key's own space: policy home_space, else the one space every policy project lives in."""
        home=self.policy.get("home_space")
        if isinstance(home,str) and SPACE.fullmatch(home):return home
        spaces={v["space"] for v in self.policy["projects"].values()}
        return next(iter(spaces)) if len(spaces)==1 else None
    def read(self,project,path,section=None):
        if project==VAULT:n=self.r.read(self.p,self.vault_ref(path))
        else:
            self._notes_scope(project)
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
        self._notes_scope(project)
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
        if project==VAULT:return self._vault_search(query,limit)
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
    def _vault_search(self,query,limit):
        """Search the home space; project notes and closed folders are left out of Core's first hits. Over a remote
        Core it is Core's vault API (_core_vault_search); a local Core, or one without that API, answers through the
        spaces search."""
        home=self.vault()
        if not isinstance(query,str) or not query.strip():return []
        rows=self._core_vault_search(home,query)
        if rows is None:
            rows=self.r.search(self.p,home,query,SEARCH_HITS) if hasattr(self.r,"search") else                 self.r.call("search",space_id=home,query=query,limit=SEARCH_HITS)
            rows=[{"path":row["ref"]["path"],"excerpt":row.get("excerpt","")} for row in rows]
        out=[]
        for row in rows:
            path=row["path"]
            if not isinstance(path,str) or vault_refusal(path) is not None:continue
            out.append({"path":path,"excerpt":row.get("excerpt") or ""})
            if len(out)>=limit:break
        return out
    def _core_vault_search(self,home,query):
        """Core's vault API search (PRJ-123): its index is keyed by file stat, so a search reads only the notes that
        changed. The spaces search first re-reads and hashes every note of the space (memory.sync): for the owner's
        vault, a minute of Core's one process on a small host, while the factory and Projects wait. None when this
        is not a remote Core or that Core has no vault API (404); then the caller uses the spaces search."""
        url=getattr(self.r,"url",None);credential=getattr(self.r,"credential",None)
        if not (isinstance(url,str) and url.endswith("/v1/spaces") and isinstance(credential,str) and credential):return None
        from urllib.error import HTTPError
        from urllib.request import Request,build_opener
        from aidford_core.remote import NoRedirect
        body={"operation":"search","space_id":home,"query":query,"limit":VAULT_HITS}
        req=Request(url[:-len("spaces")]+"vault",json.dumps(body,ensure_ascii=False).encode(),
                    {"Content-Type":"application/json","Authorization":"Bearer "+credential})
        try:
            with build_opener(NoRedirect()).open(req,timeout=20) as r:out=json.load(r)
        except HTTPError as e:
            if e.code==404:return None
            if e.code in (401,403):raise PermissionError("remote access denied") from None
            raise ValueError("vault search failed") from None
        return [{"path":x.get("path"),"excerpt":x.get("excerpt")} for x in out.get("results") or [] if isinstance(x,dict)]
    def write(self,project,path,text,mode,expected=None,signer=None):
        if project==VAULT:ref=self.vault_ref(path)
        else:ref=self.ref(project,path);self._notes_scope(project)
        # Cards are exclusively managed by the same Projects FSM. Work owns only project task folders, which a vault
        # path never reaches, so a folder of that name elsewhere in the vault holds plain notes.
        if project!=VAULT and T in path:raise PermissionError("use aidford_card; direct task edits forbidden")
        if signer is not None:
            from .privacy import guard
            guard(text,path)
            text=unsigned(text).rstrip("\n")+"\n\n"+signature(signer)
        journal=ref.path.rsplit("/",1)[-1].casefold() in {"\u0440\u0435\u0448\u0435\u043d\u0438\u044f.md","handoff.md"}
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
        row=self.check(project);ref=self.ref(project,row["path"]+"/HANDOFF.md");self._notes_scope(project)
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
        """The rules note: in a bound project, else in the memory key's own space (the note need not be a project)."""
        path=self.rules_path()
        try:project=self.resolve(path)
        except PermissionError:project=None
        try:
            if project is not None:text=self.read(project,path)["text"]
            elif self.home() and isinstance(path,str) and path.startswith(P) and relative(path)==path:
                text=self.r.read(self.p,NoteRef(space_id=self.home(),path=path))["text"]
            else:return {"path":path,"error":"rules note is outside the bound projects"}
        except FileNotFoundError:return {"path":path,"error":"rules note not found"}
        except (PermissionError,ValueError):return {"path":path,"error":"rules note is not readable with this server's memory key"}
        return {"path":path,"text":text if len(text)<=limit else text[:limit]+"\n[truncated; read the note]"}
    def changes(self,project,since):
        """One page of Core's change journal for the project's space, filtered to the project."""
        row=self.check(project);prefix=row["path"]+"/";self._notes_scope(project)
        if not isinstance(since,int) or since<0:raise ValueError("invalid cursor")
        page=self.r.changes(self.p,row["space"],since) if hasattr(self.r,"changes") else self.r.call("changes",space_id=row["space"],since=since)
        events=[{k:e.get(k) for k in ("seq","path","actor","at","revision")} for e in page["events"] if str(e.get("path","")).startswith(prefix)]
        return {"events":events,"next_since":page["next_since"],"possibly_more":page["possibly_more"]}
    def latest_change(self,project):
        """Newest sequence number of the space journal (exponential, then binary search; Core lists forward only)."""
        row=self.check(project);self._notes_scope(project)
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
        return self.work(actor)
    def work(self,actor=None):
        """Work tracker of the reader profile, or of an approved actor's profile, for calls not bound to one project
        (the catalog, project creation)."""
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
        # Core holds a planner key to drafts and the planner surface. An owner key planning through MCP has the
        # owner's whole surface (MCP-114): any column on creation, any action; it only waits for another actor's lease.
        if operation=="create":
            if path is not None or version is not None or action is not None:raise ValueError("creation arguments")
            return remote.work_call("create",row["space"],row["path"],**args)
        if operation=="command":
            if not version or not action:raise ValueError("version and action required")
            ref=self.ref(project,path)
            if role=="human" and action not in STOPS:self._not_leased(self.card(project,path),config["actor"])
            return remote.work_call("command",ref.space_id,ref.path,expected=version,action=action,**args)
        raise ValueError("unknown planner operation")

    def card(self,project,path):
        ref=self.ref(project,path);t=self.tracker(project);c=t.get(ref.space_id,ref.path)
        return c
    def command(self,project,path,expected,action,data,actor,command_id):
        ref=self.ref(project,path);t=self.tracker(project,actor)
        role=self.work_identity(actor)[1] if self.remote else "bot"
        if role=="bot" and action not in BOT_ACTIONS:raise PermissionError("executor action")
        # The owner's key acts as the owner does in Projects (MCP-114); Core decides. It needs no lease and would
        # break a running executor's: wait for its release, unless the action stops that executor.
        if role=="human" and action not in STOPS:self._not_leased(t.get(ref.space_id,ref.path),actor)
        return t.command(ref.space_id,ref.path,expected,action,data,role,command_id,actor)
    def owner(self,actor):
        """The actor, when it is the owner's own Work key (work_profiles.actors role human) on a remote Core."""
        if not self.remote or not actor or self.work_identity(actor)[1]!="human":
            raise PermissionError("needs the owner's own Work key (an actor with role human in work_profiles)")
        return actor
    def create_project(self,title,actor,command_id):
        """A new project in its own Core space, owned by the owner (Core project_create); served at once (MCP-114)."""
        self.owner(actor)
        if not isinstance(title,str) or title!=title.strip() or not title or len(title)>117 \
           or title in (".","..") or any(ord(ch)<32 or ch in '\\/:*?"<>|#[]' for ch in title):
            raise ValueError("project title: up to 117 characters, none of \\ / : * ? \" < > | # [ ], no leading or trailing space")
        if not isinstance(command_id,str) or not 0<len(command_id)<=100:raise ValueError("stable command ID required")
        made=self.work(actor).project(title,command_id)
        self._refresh(0)
        return {"project":self.name_of(made["space"],made["path"]),"space":made["space"],"path":made["path"],"title":made["title"]}
    def inbox(self,actor,create=True):
        """The owner's common inbox (MCP-114): policy inbox (a project name), else the project «Входящие» found in
        Core, else one created now as the owner's own project space. One fixed command ID makes the creation
        idempotent in Core, so concurrent first uses get the same space."""
        want=self.policy.get("inbox")
        if want is not None:
            self.check(want);return want
        def found():
            hits=sorted((v["source"]!="policy",k) for k,v in self.projects().items() if v["path"]==P+INBOX)
            return hits[0][1] if hits else None
        name=found()
        if name is None and self.discover and create:
            self._refresh(0);name=found()
        if name is not None or not create:return name
        if not self.discover:raise PermissionError("no common inbox: name one in the policy (inbox) or turn discovery on")
        name=self.create_project(INBOX,actor,INBOX_COMMAND)["project"]
        if name is None:raise RuntimeError("the common inbox was created but Core's catalog does not list it yet; try again")
        return name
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
