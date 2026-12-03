"""Common space API. The trusted host authenticates the principal, not Core."""
from __future__ import annotations
import json,os,sqlite3,stat,unicodedata,uuid,re,hashlib,tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from pydantic import Field,field_validator
from .contracts import Frozen,relative
from .memory import Memory,Conflict,now,version

Kind=Literal["private","shared","project","system"]
ID=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$"
MAX_NOTE=4*1024*1024
HIDDEN={"system","система","secrets","секреты"}

class Principal(Frozen):
    subject:str=Field(pattern=ID)

class Space(Frozen):
    schema_version:Literal[1]=1
    id:str=Field(pattern=ID)
    owner:str=Field(pattern=ID)
    kind:Kind
    title:str=Field(min_length=1,max_length=120)
    revision:int=Field(ge=1)

def note_path(value):
    p=relative(value)
    if p!=value or unicodedata.normalize("NFC",p)!=p or not p.endswith(".md"):
        raise ValueError("canonical relative Markdown path required")
    if len(p)>500 or any(len(x)>120 for x in p.split("/")):
        raise ValueError("note path too long")
    return p

class NoteRef(Frozen):
    schema_version:Literal[1]=1
    space_id:str=Field(pattern=ID)
    path:str
    @field_validator("path")
    @classmethod
    def valid(cls,v):return note_path(v)

# Ordinary document and media attachments only; no arbitrary binary access.
ASSET_SUFFIXES={".base",".pdf",".png",".jpg",".jpeg",".gif",".webp",".svg",".txt",".csv",".tsv",".xlsx",".docx",".pptx",".ics",".oga",".ogg",".mp3",".wav",".mp4",".webm"}
MAX_ASSET=64*1024*1024

def asset_path(value):
    p=relative(value)
    if p!=value or unicodedata.normalize("NFC",p)!=p or Path(p).suffix.lower() not in ASSET_SUFFIXES:
        raise ValueError("unsupported attachment path")
    if len(p)>500 or any(len(x)>120 for x in p.split("/")):raise ValueError("attachment path too long")
    return p

class AssetRef(Frozen):
    schema_version:Literal[1]=1
    space_id:str=Field(pattern=ID)
    path:str
    @field_validator("path")
    @classmethod
    def valid(cls,v):return asset_path(v)

def safe_node(p,file=False):
    try:s=p.lstat()
    except FileNotFoundError:return
    if stat.S_ISLNK(s.st_mode) or getattr(s,"st_file_attributes",0)&0x400:
        raise PermissionError("linked storage node")
    if file:
        if not stat.S_ISREG(s.st_mode) or s.st_nlink!=1:raise PermissionError("unsafe storage file")
    elif not stat.S_ISDIR(s.st_mode):raise PermissionError("unsafe storage directory")

class _SpaceMemory(Memory):
    def __init__(self,root,space_id,kind):
        safe_node(root)
        self.space_id=space_id;self.kind=kind
        for suffix in ("","-wal","-shm","-journal"):
            safe_node(root/(".aidford-index.sqlite"+suffix),True)
        super().__init__(root)
    def path(self,name):
        return self._resource(note_path(name))
    def asset(self,name):
        return self._resource(asset_path(name))
    def _resource(self,name):
        p=self.root/name;safe_node(self.root)
        if self.kind!="system" and p.relative_to(self.root).parts[0].casefold() in HIDDEN:
            raise PermissionError("system content is excluded")
        parent=self.root;parts=p.relative_to(self.root).parts
        for i,part in enumerate(parts):
            if parent.is_dir():
                matches=[q.name for q in parent.iterdir() if q.name.casefold()==part.casefold()]
                if matches and matches!=[part]:raise PermissionError("case collision")
            parent=parent/part;safe_node(parent,i==len(parts)-1)
        if not p.resolve().is_relative_to(self.root):raise PermissionError("outside space")
        return p
    def _authorize_write(self,name,actor,project):
        if not actor or project!=self.space_id:raise PermissionError("space identity")
    def read(self,name,section=None):
        p=self.path(name)
        if p.stat().st_size>MAX_NOTE:raise ValueError("note too large")
        return super().read(name,section)
    def _iter_notes(self):
        for base,dirs,files in os.walk(self.root,followlinks=False):
            parent=Path(base)
            for d in dirs[:]:
                try:
                    safe_node(parent/d)
                    if d.startswith(".") or (parent==self.root and self.kind!="system" and d.casefold() in HIDDEN):dirs.remove(d)
                except PermissionError:dirs.remove(d)
            for f in files:
                if f.endswith(".md"):
                    p=parent/f
                    try:self.path(p.relative_to(self.root).as_posix())
                    except (ValueError,PermissionError,OSError):continue
                    yield p

class SpaceRegistry:
    """Serialized ACL checks, shared Markdown engine. Not a process sandbox."""
    def __init__(self,root):
        raw=Path(root).absolute();safe_node(raw)
        self.root=raw.resolve();self.root.mkdir(parents=True,exist_ok=True)
        self.spaces=self.root/"spaces";safe_node(self.spaces);self.spaces.mkdir(exist_ok=True)
        self.db=self.root/"spaces.sqlite"
        with self._tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS spaces(id TEXT PRIMARY KEY,owner TEXT NOT NULL,kind TEXT NOT NULL,title TEXT NOT NULL,revision INTEGER NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS grants(space TEXT NOT NULL,subject TEXT NOT NULL,rights TEXT NOT NULL,PRIMARY KEY(space,subject))")
            c.execute("CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY AUTOINCREMENT,space TEXT NOT NULL,subject TEXT NOT NULL,action TEXT NOT NULL,at TEXT NOT NULL,detail TEXT NOT NULL)")
    @contextmanager
    def _tx(self):
        safe_node(self.root);safe_node(self.spaces)
        for suffix in ("","-wal","-shm","-journal"):safe_node(Path(str(self.db)+suffix),True)
        c=sqlite3.connect(self.db,timeout=30,isolation_level=None)
        c.row_factory=sqlite3.Row
        try:
            c.execute("BEGIN IMMEDIATE");yield c;c.commit()
        except BaseException:c.rollback();raise
        finally:c.close()
    @staticmethod
    def _subject(principal):
        if not isinstance(principal,Principal):raise PermissionError("verified principal required")
        return principal.subject
    @staticmethod
    def _audit(c,s,subject,action,detail=None):
        c.execute("INSERT INTO audit(space,subject,action,at,detail) VALUES(?,?,?,?,?)",(s,subject,action,now(),json.dumps(detail or {},ensure_ascii=False)))
    def _space(self,c,space_id,subject,right="read"):
        row=c.execute("SELECT * FROM spaces WHERE id=?",(space_id,)).fetchone()
        if row is None:raise PermissionError("space unavailable")
        s=Space(**dict(row))
        if s.owner==subject:return s
        if right=="admin" or s.kind in {"private","system"}:raise PermissionError("space unavailable")
        g=c.execute("SELECT rights FROM grants WHERE space=? AND subject=?",(s.id,subject)).fetchone()
        if not g or right not in json.loads(g[0]):raise PermissionError("space unavailable")
        return s
    def _memory(self,s):
        folder=self.spaces/s.id;safe_node(folder)
        notes=folder/"notes";safe_node(notes)
        if not notes.is_dir():raise PermissionError("space storage unavailable")
        return _SpaceMemory(notes,s.id,s.kind)
    def _create(self,c,subject,kind,title):
        s=Space(id=uuid.uuid4().hex,owner=subject,kind=kind,title=title,revision=1)
        folder=self.spaces/s.id;folder.mkdir();(folder/"notes").mkdir()
        c.execute("INSERT INTO spaces VALUES(?,?,?,?,?)",(s.id,s.owner,s.kind,s.title,s.revision))
        self._audit(c,s.id,subject,"create")
        return s
    def create(self,principal,kind,title):
        subject=self._subject(principal)
        with self._tx() as c:return self._create(c,subject,kind,title)
    def get(self,principal,space_id):
        with self._tx() as c:return self._space(c,space_id,self._subject(principal))
    def list(self,principal):
        subject=self._subject(principal)
        with self._tx() as c:
            return [Space(**dict(row)) for row in c.execute("SELECT s.* FROM spaces s WHERE s.owner=? OR (s.kind IN ('shared','project') AND EXISTS(SELECT 1 FROM grants g WHERE g.space=s.id AND g.subject=?)) ORDER BY s.title,s.id",(subject,subject))]
    def members(self,principal,space_id):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,space_id,subject,"admin")
            return [{"subject":s.owner,"rights":["read","write","export","share"]}]+[{"subject":r["subject"],"rights":json.loads(r["rights"])} for r in c.execute("SELECT subject,rights FROM grants WHERE space=? ORDER BY subject",(s.id,))]
    def grant(self,principal,space_id,member,rights,expected_revision):
        subject=self._subject(principal);member=Principal(subject=member).subject
        rights=sorted(set(rights))
        if "read" not in rights or any(r not in {"read","write","export"} for r in rights):raise ValueError("explicit read grant required")
        with self._tx() as c:
            s=self._space(c,space_id,subject,"admin")
            if s.kind not in {"shared","project"} or member==subject:raise PermissionError("cannot share space")
            if s.revision!=expected_revision:raise Conflict("stale space revision")
            c.execute("INSERT OR REPLACE INTO grants VALUES(?,?,?)",(s.id,member,json.dumps(rights)))
            c.execute("UPDATE spaces SET revision=revision+1 WHERE id=?",(s.id,))
            self._audit(c,s.id,subject,"grant",{"member":member,"rights":rights})
            return self._space(c,s.id,subject)
    def revoke(self,principal,space_id,member,expected_revision):
        subject=self._subject(principal);member=Principal(subject=member).subject
        with self._tx() as c:
            s=self._space(c,space_id,subject,"admin")
            if s.revision!=expected_revision:raise Conflict("stale space revision")
            if member==s.owner:raise PermissionError("cannot revoke owner")
            c.execute("DELETE FROM grants WHERE space=? AND subject=?",(s.id,member))
            c.execute("UPDATE spaces SET revision=revision+1 WHERE id=?",(s.id,))
            self._audit(c,s.id,subject,"revoke",{"member":member})
            return self._space(c,s.id,subject)
    def rights(self,principal,space_id):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,space_id,subject)
            if s.owner==subject:return ["read","write","export","share"]
            return json.loads(c.execute("SELECT rights FROM grants WHERE space=? AND subject=?",(s.id,subject)).fetchone()[0])
    def read(self,principal,ref,section=None):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,ref.space_id,subject);out=self._memory(s).read(ref.path,section)
            self._audit(c,s.id,subject,"read",{"path":ref.path})
            return {**out,"ref":ref.model_dump()}
    def write(self,principal,ref,text,mode="create",expected=None):
        subject=self._subject(principal)
        if not isinstance(text,str) or len(text.encode())>MAX_NOTE:raise ValueError("note too large")
        with self._tx() as c:
            s=self._space(c,ref.space_id,subject,"write");m=self._memory(s)
            if mode=="append":
                old=m.read(ref.path)
                if old["version"]!=expected:raise Conflict("stale version")
                if len((old["text"]+"\n\n"+text).encode())>MAX_NOTE:raise ValueError("note too large")
            out=m.write(ref.path,text,mode,subject,s.id,expected)
            self._audit(c,s.id,subject,"write",{"path":ref.path,"version":out["version"]})
            return {**out,"ref":ref.model_dump()}
    @staticmethod
    def _notes(m,s):
        rows=[]
        for p in sorted(m._iter_notes()):
            try:n=m.read(p.relative_to(m.root).as_posix())
            except (OSError,ValueError,PermissionError,UnicodeError):continue
            rows.append({"ref":NoteRef(space_id=s.id,path=n["path"]).model_dump(),"version":n["version"]})
        return rows
    def notes(self,principal,space_id):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,space_id,subject);return self._notes(self._memory(s),s)
    def search(self,principal,space_id,query,limit=10):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,space_id,subject);m=self._memory(s);rows=[]
            terms=re.findall(r"\w+",query)[:12]
            for hit in m.search(query,limit):
                try:
                    note=m.read(hit["path"])
                    if not all(t.casefold() in note["text"].casefold() for t in terms):continue
                except (OSError,ValueError,PermissionError,UnicodeError):continue
                offset=max(0,note["text"].casefold().find(terms[0].casefold())-60) if terms else 0
                rows.append({"ref":NoteRef(space_id=s.id,path=hit["path"]).model_dump(),"version":note["version"],"excerpt":note["text"][offset:offset+240]})
            self._audit(c,s.id,subject,"search")
            return rows
    def graph(self,principal,space_id):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,space_id,subject);m=self._memory(s)
            paths=[n["ref"]["path"] for n in self._notes(m,s)];edges=[]
            for path in paths:
                try:links=m.links(path)
                except (OSError,ValueError,PermissionError,UnicodeError):continue
                for target in links:
                    candidates=[p for p in paths if p==target or p==target+".md" or Path(p).stem==target]
                    edges.append({"source":NoteRef(space_id=s.id,path=path).model_dump(),"target":NoteRef(space_id=s.id,path=candidates[0]).model_dump() if len(candidates)==1 else None,"label":target})
            return edges
    def changes(self,principal,space_id,since=0):
        if not isinstance(since,int) or since<0:raise ValueError("invalid cursor")
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,space_id,subject);m=self._memory(s);raw=m.changes(since);rows=[]
            for r in raw:
                try:m.path(r["path"])
                except (ValueError,PermissionError,OSError):continue
                rows.append({**r,"ref":NoteRef(space_id=s.id,path=r["path"]).model_dump()})
            return {"events":rows,"next_since":raw[-1]["seq"] if raw else since,"possibly_more":len(raw)==100}
    def audit(self,principal,space_id,since=0):
        if not isinstance(since,int) or since<0:raise ValueError("invalid cursor")
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,space_id,subject,"admin")
            rows=[{**dict(r),"detail":json.loads(r["detail"])} for r in c.execute("SELECT * FROM audit WHERE space=? AND seq>? ORDER BY seq LIMIT 100",(s.id,since))]
            return {"events":rows,"next_since":rows[-1]["seq"] if rows else since}
    def delete(self,principal,ref,expected):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,ref.space_id,subject,"write");m=self._memory(s);p=m.path(ref.path)
            if p.name.casefold() in {"решения.md","handoff.md"}:raise PermissionError("append-only journal")
            with m.connect() as index:
                index.execute("BEGIN IMMEDIATE")
                old=m.read(ref.path)
                if old["version"]!=expected:raise Conflict("stale version")
                p.unlink()
                for table in ("notes","note_versions","note_links","card_claims"):
                    index.execute("DELETE FROM "+table+" WHERE path=?",(ref.path,))
                index.execute("INSERT INTO changes(path,actor,at,revision) VALUES(?,?,?,?)",(ref.path,subject,now(),"deleted"))
            self._audit(c,s.id,subject,"delete",{"path":ref.path})
            return {"ref":ref.model_dump(),"deleted":True}
    def assets(self,principal,space_id):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,space_id,subject);m=self._memory(s);rows=[]
            for base,dirs,files in os.walk(m.root,followlinks=False):
                parent=Path(base)
                for d in dirs[:]:
                    try:
                        safe_node(parent/d)
                        if d.startswith(".") or (parent==m.root and s.kind!="system" and d.casefold() in HIDDEN):dirs.remove(d)
                    except PermissionError:dirs.remove(d)
                for f in files:
                    name=(parent/f).relative_to(m.root).as_posix()
                    try:
                        p=m.asset(name);size=p.stat().st_size
                    except (OSError,PermissionError,ValueError):continue
                    rows.append({"ref":AssetRef(space_id=s.id,path=name).model_dump(),"bytes":size})
            return sorted(rows,key=lambda x:x["ref"]["path"])
    def read_asset(self,principal,ref):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,ref.space_id,subject);p=self._memory(s).asset(ref.path)
            if p.stat().st_size>MAX_ASSET:raise ValueError("attachment too large")
            data=p.read_bytes()
            if len(data)>MAX_ASSET:raise ValueError("attachment too large")
            self._audit(c,s.id,subject,"read_asset",{"path":ref.path})
            return {"ref":ref.model_dump(),"data":data,"version":hashlib.sha256(data).hexdigest()}
    def write_asset(self,principal,ref,data,mode="create",expected=None):
        subject=self._subject(principal)
        if not isinstance(data,bytes) or len(data)>MAX_ASSET:raise ValueError("attachment too large")
        if mode not in {"create","replace"}:raise ValueError("attachment mode")
        with self._tx() as c:
            s=self._space(c,ref.space_id,subject,"write");m=self._memory(s);p=m.asset(ref.path)
            def current():
                if not p.exists():return None
                if p.stat().st_size>MAX_ASSET:raise ValueError("attachment too large")
                return hashlib.sha256(p.read_bytes()).hexdigest()
            old=current()
            if mode=="create" and old is not None:raise Conflict("attachment exists")
            if mode=="replace" and (old is None or old!=expected):raise Conflict("stale attachment version")
            p.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as tmp:
                tmp.write(data);tmp.flush();os.fsync(tmp.fileno())
            try:
                m.asset(ref.path)
                if current()!=old:raise Conflict("external edit")
                os.replace(tmp.name,p)
            finally:
                if os.path.exists(tmp.name):os.unlink(tmp.name)
            sha=hashlib.sha256(data).hexdigest()
            self._audit(c,s.id,subject,"write_asset",{"path":ref.path,"version":sha})
            return {"ref":ref.model_dump(),"bytes":len(data),"version":sha}
    def export(self,principal,space_id):
        subject=self._subject(principal)
        with self._tx() as c:
            s=self._space(c,space_id,subject,"export");m=self._memory(s);rows=[];size=0
            for p in sorted(m._iter_notes()):
                n=m.read(p.relative_to(m.root).as_posix());size+=len(n["text"].encode())
                if size>32*1024*1024 or len(rows)>=10000:raise ValueError("export limit")
                rows.append(n)
            self._audit(c,s.id,subject,"export",{"count":len(rows)})
            return {"schema_version":1,"space":s.model_dump(),"notes":rows}
    def import_copy(self,principal,bundle,title=None,kind="private"):
        subject=self._subject(principal)
        if bundle.get("schema_version")!=1:raise ValueError("unsupported manifest")
        source=Space.model_validate(bundle["space"]);rows=bundle["notes"]
        if not isinstance(rows,list) or len(rows)>10000:raise ValueError("import limit")
        seen=set();size=0
        for n in rows:
            p=note_path(n["path"]);t=n["text"]
            if not isinstance(t,str) or version(t)!=n["version"]:raise ValueError("note integrity")
            b=len(t.encode());size+=b
            if b>MAX_NOTE or size>32*1024*1024 or p.casefold() in seen:raise ValueError("import limit or duplicate")
            seen.add(p.casefold())
        s=None
        try:
            with self._tx() as c:
                s=self._create(c,subject,kind,title or source.title);m=self._memory(s)
                for n in rows:m.write(n["path"],n["text"],"create",subject,s.id)
                self._audit(c,s.id,subject,"import",{"source":source.id,"count":len(rows)})
                return s
        except BaseException:
            if s:
                import shutil
                shutil.rmtree(self.spaces/s.id,ignore_errors=True)
            raise
