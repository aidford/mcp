from __future__ import annotations
import hashlib, os, re, tempfile
from pathlib import Path
from contextlib import contextmanager
import sqlite3
import yaml
from datetime import datetime, timezone
from .contracts import relative

def version(text): return hashlib.sha256(text.encode()).hexdigest()
def now(): return datetime.now(timezone.utc).isoformat()
class Conflict(Exception): pass
class Memory:
    """Canonical Markdown, optimistic edits, project-scoped access, rebuildable search."""
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / ".aidford-index.sqlite"
        with self.connect() as c:
            c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS notes USING fts5(path UNINDEXED, body, tokenize='unicode61')")
            c.execute("CREATE TABLE IF NOT EXISTS changes(seq INTEGER PRIMARY KEY, path TEXT, actor TEXT, at TEXT, revision TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS card_claims(path TEXT PRIMARY KEY, actor TEXT NOT NULL, expires REAL NOT NULL)")
    @contextmanager
    def connect(self):
        c=sqlite3.connect(self.db,timeout=20)
        try:
            c.execute("PRAGMA journal_mode=WAL")
            with c: yield c
        finally: c.close()
    def path(self, name):
        name=relative(name)
        if not name.startswith(("Проекты/","Знания/")) or not name.endswith(".md") or any(x.casefold() in {"system","personal","ключница","attachments","tasks"} for x in Path(name).parts):
            raise PermissionError("outside allowed notes")
        p=self.root/name
        if any(x.is_symlink() for x in [p,*p.parents] if x!=self.root and self.root in x.parents):
            raise PermissionError("symlink")
        if not p.resolve().is_relative_to(self.root): raise PermissionError("outside root")
        return p
    def read(self, name, section=None):
        p=self.path(name)
        t=p.read_text(encoding="utf-8-sig")
        body=t
        if section:
            lines=t.splitlines(); start=None; level=0
            for i,line in enumerate(lines):
                m=re.match(r"^(#{1,6}) (.+)",line)
                if not m: continue
                if start is not None and len(m[1])<=level:
                    body="\n".join(lines[start:i]); break
                if start is None and section.casefold() in m[2].casefold():
                    start=i; level=len(m[1])
            else: body="\n".join(lines[start:]) if start is not None else ""
        return {"path":name,"text":body,"version":version(t)}
    def write(self,name,text,mode,actor,project,expected=None):
        p=self.path(name)
        if not actor or not project or "/" in project or "\\" in project: raise PermissionError("identity")
        own=name.startswith("Проекты/"+project+"/")
        if not own: raise PermissionError("only own project may write")
        if re.search(r"(?i)(-----BEGIN .*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{30,}|\bsk-[A-Za-z0-9_-]{20,}|(?:password|api[_-]?key|secret)\s*[:=]\s*\S+)",text): raise ValueError("sensitive content")
        if mode not in {"create","append","replace"}: raise ValueError("mode")
        if mode=="replace" and p.name in {"Решения.md","HANDOFF.md"}: raise PermissionError("append-only journal")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            old=p.read_text(encoding="utf-8-sig") if p.exists() else None
            if mode=="create" and old is not None: raise Conflict("exists")
            if mode=="replace" and (old is None or expected!=version(old)): raise Conflict("stale version")
            if mode=="append" and old is None: raise FileNotFoundError(name)
            out=(old+"\n\n" if mode=="append" else "")+text
            p.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as tmp:
                tmp.write(out.encode("utf-8")); tmp.flush(); os.fsync(tmp.fileno())
            try:
                if (p.read_text(encoding="utf-8-sig") if p.exists() else None)!=old: raise Conflict("external edit")
                os.replace(tmp.name,p)
            finally:
                if os.path.exists(tmp.name): os.unlink(tmp.name)
            c.execute("DELETE FROM notes WHERE path=?",(name,))
            c.execute("INSERT INTO notes VALUES(?,?)",(name,out))
            c.execute("INSERT INTO changes(path,actor,at,revision) VALUES(?,?,?,?)",(name,actor,now(),version(out)))
        return self.read(name)
    def rebuild(self):
        with self.connect() as c:
            c.execute("DELETE FROM notes")
            for p in self.root.rglob("*.md"):
                n=p.relative_to(self.root).as_posix()
                try: c.execute("INSERT INTO notes VALUES(?,?)",(n,self.read(n)["text"]))
                except (ValueError,PermissionError,OSError,UnicodeError): continue
    def search(self, query, limit=10):
        self.rebuild()
        terms=re.findall(r"\w+",query,flags=re.UNICODE)
        if not terms:return []
        q=" AND ".join('"'+t+'"' for t in terms[:12])
        with self.connect() as c:
            return [{"path":p,"excerpt":s} for p,s in c.execute("SELECT path,snippet(notes,1,'[',']','...',18) FROM notes WHERE notes MATCH ? ORDER BY rank LIMIT ?",(q,min(50,max(1,limit))))]
    def changes(self,since=0):
        with self.connect() as c:
            return [dict(zip(("seq","path","actor","at","revision"),r)) for r in c.execute("SELECT seq,path,actor,at,revision FROM changes WHERE seq>? ORDER BY seq LIMIT 100",(since,))]
    def brief(self, project):
        result={}
        for name in (project+".md","Состояние.md","HANDOFF.md"):
            try: result[name]=self.read(f"Проекты/{project}/{name}")["text"][-4000:]
            except FileNotFoundError: pass
        return result
    def links(self,name):
        return list(dict.fromkeys(re.findall(r"\[\[([^\]|]+)",self.read(name)["text"])))


    def tasks(self, project):
        folder=self.path(f"Проекты/{project}/Задачи/placeholder.md").parent
        rows=[]
        for p in sorted(folder.glob("*.md")):
            n=p.relative_to(self.root).as_posix()
            note=self.read(n)
            header,body=frontmatter(note["text"])
            rows.append({"path":n,"title":p.stem,"properties":header,"version":note["version"]})
        return sorted(rows,key=lambda x:(str(x["properties"].get("status","")),int(x["properties"].get("pos",0))))

    def task_add(self, project, title, text, actor, column="Очередь", tags=()):
        if not title.strip() or any(x in title for x in '/\\:*?"<>|#^[]') or title in {".",".."}:
            raise ValueError("invalid card title")
        name=f"Проекты/{project}/Задачи/{title}.md"
        props={"status":column,"created":now()[:10],"pos":len(self.tasks(project))*10,"tags":list(tags)}
        return self.write(name,serialize(props,text),"create",actor,project)

    def task_move(self, name, column, actor, project, expected):
        if not name.startswith(f"Проекты/{project}/Задачи/"): raise PermissionError("outside cards")
        note=self.read(name)
        if expected!=note["version"]: raise Conflict("stale card")
        props,body=frontmatter(note["text"])
        props["status"]=column
        if column in {"Готово","Сделано"}: props["done"]=True
        else: props.pop("done",None)
        if column=="Архив": props["closed"]=now()[:10]
        else: props.pop("closed",None)
        return self.write(name,serialize(props,body),"replace",actor,project,expected)

    def claim(self,name,actor,project,ttl=300):
        import time
        if not name.startswith(f"Проекты/{project}/Задачи/") or not self.path(name).is_file(): raise PermissionError("outside cards")
        if not 1<=ttl<=3600: raise ValueError("ttl")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT actor,expires FROM card_claims WHERE path=?",(name,)).fetchone()
            if row and row[0]!=actor and row[1]>time.time(): raise Conflict("card already claimed")
            c.execute("INSERT OR REPLACE INTO card_claims VALUES(?,?,?)",(name,actor,time.time()+ttl))

    def release(self,name,actor):
        with self.connect() as c:
            c.execute("DELETE FROM card_claims WHERE path=? AND actor=?",(name,actor))

    def handoff(self,project,text,actor):
        name=f"Проекты/{project}/HANDOFF.md"
        entry=f"## {now()} · {actor}\n\n{text}"
        return self.write(name,entry,"append" if self.path(name).exists() else "create",actor,project)

def frontmatter(text):
    if not text.startswith("---\n"): return {},text
    parts=text.split("---\n",2)
    if len(parts)!=3: raise ValueError("invalid frontmatter")
    props=yaml.safe_load(parts[1]) or {}
    if not isinstance(props,dict): raise ValueError("frontmatter must be a map")
    return props,parts[2].lstrip("\n")

def serialize(props,body):
    return "---\n"+yaml.safe_dump(props,allow_unicode=True,sort_keys=False)+"---\n\n"+body
