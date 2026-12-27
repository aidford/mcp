"""Rebuildable, commit-pinned project facts. Never execute repository code."""
from __future__ import annotations
import ast, json, sqlite3, time, subprocess, importlib
from pathlib import Path, PurePosixPath
from ..process import background_process_options
from .gates import git
from .workspace import allowed_source

MAX_FILE=250_000
def visible(path):
    try: allowed_source(path); return True
    except (ValueError,PermissionError): return False

def syntax_facts(path,text,facts):
    # Optional language grammars; no compiler, package installation or execution.
    ext=PurePosixPath(path).suffix.lower()
    grammar={".ts":("tree_sitter_typescript","language_typescript"),".tsx":("tree_sitter_typescript","language_tsx"),".js":("tree_sitter_javascript","language"),".jsx":("tree_sitter_javascript","language"),".rs":("tree_sitter_rust","language"),".kt":("tree_sitter_kotlin","language")}.get(ext)
    if not grammar:return
    try:
        from tree_sitter import Language,Parser
        mod=importlib.import_module(grammar[0])
        parser=Parser(Language(getattr(mod,grammar[1])()))
    except (ImportError,AttributeError,TypeError,ValueError):
        facts["parse_status"]="grammar-unavailable";return
    source=text.encode("utf8")
    tree=parser.parse(source)
    facts["parse_status"]="partial-syntax" if tree.root_node.has_error else "parsed"
    declarations={"function_declaration","class_declaration","method_definition","interface_declaration","type_alias_declaration","function_item","struct_item","enum_item","trait_item","object_declaration","function_definition","variable_declarator"}
    imports={"import_statement","import_declaration","import_header","use_declaration","extern_crate_declaration"}
    stack=[tree.root_node]
    while stack:
        n=stack.pop()
        if n.type in declarations:
            name=n.child_by_field_name("name")
            if name is None:
                name=next((x for x in n.named_children if x.type in {"identifier","type_identifier","simple_identifier"}),None)
            if name:
                label=source[name.start_byte:name.end_byte].decode("utf8",errors="replace")
                facts["symbols"].append({"name":label[:200],"kind":n.type,"line":n.start_point.row+1})
                if label.startswith("test_"):facts["tests"].append({"name":label,"line":n.start_point.row+1})
        if n.type in imports:
            src=n.child_by_field_name("source") or n.child_by_field_name("argument")
            src=src or n
            facts["imports"].append(source[src.start_byte:src.end_byte].decode("utf8",errors="replace")[:300].strip())
        stack.extend(reversed(n.named_children))

def blob_batch(repo,entries):
    """Read only changed bounded blobs, using Git's batch protocol."""
    group=[];total=0
    def read_group(items):
        if not items:return {}
        request=("\n".join(dict.fromkeys(b for b,size in items))+"\n").encode("ascii")
        r=subprocess.run(["git","-C",str(repo),"cat-file","--batch"],input=request,capture_output=True,timeout=45,**background_process_options())
        if r.returncode:raise RuntimeError("git batch read failed")
        out={};pos=0
        while pos<len(r.stdout):
            end=r.stdout.index(b"\n",pos)
            oid,kind,size=r.stdout[pos:end].decode("ascii").split()
            size=int(size);pos=end+1
            if kind!="blob" or size>MAX_FILE:raise RuntimeError("unexpected git object")
            out[oid]=r.stdout[pos:pos+size];pos+=size
            if r.stdout[pos:pos+1]!=b"\n":raise RuntimeError("invalid git batch framing")
            pos+=1
        return out
    for blob,size in entries:
        if group and total+size>4_000_000:
            yield read_group(group);group=[];total=0
        group.append((blob,size));total+=size
    if group:yield read_group(group)

def analyze(path,text):
    p=PurePosixPath(path)
    facts={"language":{".py":"python",".ts":"typescript",".tsx":"typescript",".js":"javascript",".jsx":"javascript",".rs":"rust",".kt":"kotlin",".md":"markdown",".toml":"toml",".json":"json",".yaml":"yaml",".yml":"yaml"}.get(p.suffix.lower(),"unknown"),"symbols":[],"imports":[],"tests":[],"links":[],"parse_status":"metadata-only"}
    if p.suffix==".py":
        try: tree=ast.parse(text)
        except SyntaxError: facts["parse_status"]="syntax-error"; return facts
        facts["parse_status"]="parsed"
        for node in ast.walk(tree):
            if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                facts["symbols"].append({"name":node.name,"kind":type(node).__name__,"line":node.lineno})
                if node.name.startswith("test_") and not isinstance(node,ast.ClassDef):
                    facts["tests"].append({"name":node.name,"line":node.lineno})
            elif isinstance(node,ast.Import): facts["imports"].extend(a.name for a in node.names)
            elif isinstance(node,ast.ImportFrom): facts["imports"].append("."*node.level+(node.module or ""))
    elif p.suffix==".md":
        import re
        facts["links"]=list(dict.fromkeys(re.findall(r"\[\[([^\]|]+)",text)))
        facts["symbols"]=[{"name":line.lstrip("# ").strip(),"kind":"heading","line":i} for i,line in enumerate(text.splitlines(),1) if re.match(r"^#{1,6} ",line)]
        facts["parse_status"]="parsed"
    elif p.name=="package.json":
        try:
            obj=json.loads(text)
            facts["imports"]=sorted(set(obj.get("dependencies",{}))|set(obj.get("devDependencies",{})))
            facts["scripts"]=sorted(obj.get("scripts",{}))
            facts["parse_status"]="parsed"
        except (ValueError,TypeError): facts["parse_status"]="invalid-json"
    elif p.suffix.lower() in {".ts",".tsx",".js",".jsx",".rs",".kt"}:
        syntax_facts(path,text,facts)
    facts["imports"]=sorted(set(facts["imports"]))
    return facts

class ProjectIndex:
    def __init__(self,workspace):
        self.w=workspace
        self.path=workspace.data/"project-index.sqlite"
        with self.connect() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS facts(path TEXT PRIMARY KEY,blob TEXT NOT NULL,body TEXT NOT NULL);
            CREATE VIRTUAL TABLE IF NOT EXISTS fact_search USING fts5(path UNINDEXED,body,tokenize='unicode61');
            """)
    def connect(self):
        return sqlite3.connect(self.path,timeout=30)
    def refresh(self):
        repo=self.w.repo; sha=git(repo,"rev-parse","HEAD")
        raw=git(repo,"ls-tree","-r","-l","-z",sha,binary=True)
        entries={}
        for row in raw.split(b"\0"):
            if not row:continue
            header,path=row.split(b"\t",1)
            mode,kind,blob,size=header.decode().split()
            name=path.decode("utf-8",errors="strict")
            if mode in {"100644","100755"} and kind=="blob" and visible(name):
                entries[name]=(blob,int(size))
        counts={"added":0,"updated":0,"removed":0,"unchanged":0}
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            prior=dict(c.execute("SELECT path,blob FROM facts"))
            for name in prior.keys()-entries.keys():
                c.execute("DELETE FROM facts WHERE path=?",(name,))
                c.execute("DELETE FROM fact_search WHERE path=?",(name,))
                counts["removed"]+=1
            changed={name:(blob,size) for name,(blob,size) in entries.items() if prior.get(name)!=blob}
            counts["unchanged"]=len(entries)-len(changed)
            by_blob={}
            for name,(blob,size) in changed.items():
                by_blob.setdefault(blob,[]).append((name,size))
            def save(name,blob,size,data):
                if data is None:
                    facts={"parse_status":"too-large","language":"unknown","symbols":[],"imports":[],"tests":[],"links":[]}
                else:
                    try:
                        if b"\0" in data:raise UnicodeError("binary")
                        facts=analyze(name,data.decode("utf-8-sig"))
                    except UnicodeError:
                        facts={"parse_status":"binary","language":"unknown","symbols":[],"imports":[],"tests":[],"links":[]}
                facts["bytes"]=size
                body=json.dumps(facts,ensure_ascii=False)
                c.execute("INSERT INTO facts VALUES(?,?,?) ON CONFLICT(path) DO UPDATE SET blob=excluded.blob,body=excluded.body",(name,blob,body))
                c.execute("DELETE FROM fact_search WHERE path=?",(name,))
                c.execute("INSERT INTO fact_search VALUES(?,?)",(name,name+" "+body))
                counts["updated" if name in prior else "added"]+=1
            for name,(blob,size) in changed.items():
                if size>MAX_FILE:save(name,blob,size,None)
            requested=[(blob,values[0][1]) for blob,values in by_blob.items() if values[0][1]<=MAX_FILE]
            for group in blob_batch(repo,requested):
                for blob,data in group.items():
                    for name,size in by_blob[blob]:save(name,blob,size,data)
            c.execute("INSERT OR REPLACE INTO meta VALUES('sha',?)",(sha,))
            c.execute("INSERT OR REPLACE INTO meta VALUES('indexed_at',?)",(str(time.time()),))
        return {"sha":sha,**counts}
    def status(self):
        sha=git(self.w.repo,"rev-parse","HEAD")
        with self.connect() as c:
            meta=dict(c.execute("SELECT key,value FROM meta"))
            count=c.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
        return {"head":sha,"indexed_sha":meta.get("sha"),"fresh":sha==meta.get("sha"),"files":count,"indexed_at":float(meta.get("indexed_at",0)),"uncommitted_changes_excluded":True}
    def search(self,query,limit=10):
        import re
        terms=re.findall(r"\w+",query)
        if not terms:return []
        state=self.status()
        with self.connect() as c:
            q=" AND ".join('"'+x+'"' for x in terms[:12])
            rows=c.execute("SELECT f.path,f.blob,f.body FROM fact_search s JOIN facts f ON f.path=s.path WHERE fact_search MATCH ? ORDER BY rank LIMIT ?",(q,min(30,max(1,limit)))).fetchall()
        return [{"path":p,"blob":b,"sha":state["indexed_sha"],"fresh":state["fresh"],"facts":json.loads(v)} for p,b,v in rows]
    def impact(self,path):
        """Static import candidates, not a complete runtime call graph."""
        state=self.status()
        p=PurePosixPath(allowed_source(path))
        if p.suffix!=".py": return {"path":path,"fresh":state["fresh"],"candidates":[],"limitation":"Python static imports only"}
        module=".".join(p.with_suffix("").parts)
        leaf=p.stem
        rows=[]
        with self.connect() as c:
            for name,body in c.execute("SELECT path,body FROM facts"):
                if name==path:continue
                facts=json.loads(body)
                hits=[x for x in facts.get("imports",[]) if x==module or x.lstrip(".").split(".")[-1]==leaf]
                if hits: rows.append({"path":name,"imports":hits,"confidence":"static candidate"})
        return {"path":path,"sha":state["indexed_sha"],"fresh":state["fresh"],"candidates":rows,"limitation":"Static import heuristic; dynamic and relative resolution may be incomplete."}
