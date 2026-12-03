"""Verified non-destructive local vault import and byte-exact backup.

This is a trusted host operation, never an untrusted remote file API.
"""
from __future__ import annotations
import hashlib,json,os,shutil,stat
from pathlib import Path
from .spaces import SpaceRegistry,Principal,safe_node,NoteRef
from .memory import now

def inventory(root,exclude_derived=False):
    root=Path(root);safe_node(root)
    if not root.is_dir():raise ValueError("vault not found")
    files={};dirs=[]
    for base,children,names in os.walk(root,followlinks=False):
        folder=Path(base);safe_node(folder)
        if folder!=root:dirs.append(folder.relative_to(root).as_posix())
        for d in children:safe_node(folder/d)
        for name in names:
            if exclude_derived and folder==root and name in {".aidford-index.sqlite"+suffix for suffix in ("","-wal","-shm","-journal")}:continue
            p=folder/name;safe_node(p,True)
            h=hashlib.sha256()
            with p.open("rb") as f:
                for chunk in iter(lambda:f.read(1024*1024),b""):h.update(chunk)
            files[p.relative_to(root).as_posix()]={"sha256":h.hexdigest(),"bytes":p.stat().st_size}
    return {"files":dict(sorted(files.items())),"directories":sorted(dirs)}

def verify_tree(source,dest):
    a=inventory(source);b=inventory(dest)
    if a!=b:raise RuntimeError("snapshot does not match source; no switch performed")
    return a

def copy_tree(source,dest,exclude_derived=False):
    source=Path(source).absolute();dest=Path(dest).absolute()
    safe_node(source)
    if not source.is_dir():raise ValueError("source missing")
    a,b=source.resolve(),dest.resolve()
    if a==b or a.is_relative_to(b) or b.is_relative_to(a):raise ValueError("overlapping vault roots")
    before=inventory(source,exclude_derived)
    dest.mkdir(parents=True,exist_ok=False)
    for name in before["directories"]:(dest/name).mkdir(parents=True,exist_ok=True)
    for name in before["files"]:
        p=source/name;safe_node(p,True)
        q=dest/name;q.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(p,q)
    if before!=inventory(source,exclude_derived) or before!=inventory(dest):
        raise RuntimeError("source changed during copy or verification failed; retry with a stable source")
    return before

def import_vault(registry,principal,source,title="JARVIS",kind="private",expected_manifest=None):
    """Copy complete source tree into a NEW owner-only space, including assets.
    Existing source and other spaces are never modified. No external upload.
    """
    if kind not in {"private","system"}:raise ValueError("full vault imports must be owner-only")
    subject=registry._subject(principal)
    source=Path(source).absolute();safe_node(source)
    if source.resolve().is_relative_to(registry.root) or registry.root.is_relative_to(source.resolve()):
        raise ValueError("overlapping registry and source")
    for suffix in ("","-wal","-shm","-journal"):
        if (source/(".aidford-index.sqlite"+suffix)).exists():raise ValueError("source contains reserved index; use an exported vault")
    s=None
    try:
        with registry._tx() as c:
            s=registry._create(c,subject,kind,title)
            folder=registry.spaces/s.id;notes=folder/"notes"
            notes.rmdir()
            manifest=copy_tree(source,notes)
            if expected_manifest is not None and manifest!=expected_manifest:raise ValueError("restore manifest mismatch")
            # Verify full byte snapshot BEFORE index creation; index is new derived state.
            summary={"schema_version":1,"space_id":s.id,"created_at":now(),"files":len(manifest["files"]),"directories":len(manifest["directories"]),"bytes":sum(f["bytes"] for f in manifest["files"].values()),"markdown":sum(p.lower().endswith(".md") for p in manifest["files"]),"manifest":manifest}
            with (folder/"migration.json").open("x",encoding="utf8") as f:json.dump(summary,f,ensure_ascii=False,indent=2)
            registry._audit(c,s.id,subject,"import_vault",{"files":summary["files"],"bytes":summary["bytes"]})
        return s,{k:v for k,v in summary.items() if k!="manifest"}
    except BaseException:
        if s:shutil.rmtree(registry.spaces/s.id,ignore_errors=True)
        raise

def verify_import(registry,principal,space_id):
    """Check the original imported files; derived indexes are excluded.
    After legitimate edits this reports differences, not a migration failure.
    """
    subject=registry._subject(principal)
    with registry._tx() as c:
        s=registry._space(c,space_id,subject,"admin");folder=registry.spaces/s.id
        safe_node(folder);safe_node(folder/"migration.json",True)
        saved=json.loads((folder/"migration.json").read_text(encoding="utf8"))
        current=inventory(folder/"notes")
        for suffix in ("","-wal","-shm","-journal"):current["files"].pop(".aidford-index.sqlite"+suffix,None)
        expected=saved["manifest"]
        a,b=expected["files"],current["files"]
        return {"space_id":s.id,"files":len(a),"bytes":saved["bytes"],"missing":len(a.keys()-b.keys()),"added":len(b.keys()-a.keys()),"changed":sum(a[p]!=b[p] for p in a.keys()&b.keys()),"directories_equal":expected["directories"]==current["directories"],"verified":expected==current}

def backup_vault(registry,principal,space_id,destination):
    """Owner-only verified backup to a NEW local directory, without derived indexes."""
    subject=registry._subject(principal);dest=Path(destination).absolute()
    if dest.exists() or dest.resolve().is_relative_to(registry.root) or registry.root.is_relative_to(dest.resolve()):
        raise ValueError("choose a new directory outside the registry")
    created=False
    try:
        with registry._tx() as c:
            s=registry._space(c,space_id,subject,"admin")
            root=registry._memory(s).root
            dest.mkdir(parents=True,exist_ok=False);created=True
            manifest=copy_tree(root,dest/"vault",exclude_derived=True)
            with (dest/"manifest.json").open("x",encoding="utf8") as f:
                json.dump({"schema_version":1,"space":s.model_dump(),"manifest":manifest},f,ensure_ascii=False,indent=2)
            registry._audit(c,s.id,subject,"backup_vault",{"files":len(manifest["files"])})
        return {"files":len(manifest["files"]),"verified":True}
    except BaseException:
        if created:shutil.rmtree(dest,ignore_errors=True)
        raise

def restore_vault(registry,principal,backup,title=None):
    """Restore as a new owner-only space; never overwrite existing memory or grants."""
    from .spaces import Space
    backup=Path(backup).absolute();safe_node(backup);safe_node(backup/"manifest.json",True)
    manifest=json.loads((backup/"manifest.json").read_text(encoding="utf8"))
    if manifest["schema_version"]!=1:raise ValueError("unsupported manifest")
    source=Space.model_validate(manifest["space"])
    return import_vault(registry,principal,backup/"vault",title or source.title,
                        "system" if source.kind=="system" else "private",manifest["manifest"])
