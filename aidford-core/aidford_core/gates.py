from __future__ import annotations
import hashlib, subprocess, tempfile, sys, os
from pathlib import Path
from .contracts import TaskContract, relative

class GateError(RuntimeError): pass

def git(repo, *args, binary=False, timeout=45):
    p=subprocess.run(["git","-C",str(repo),*args],capture_output=True,stdin=subprocess.DEVNULL,timeout=timeout)
    if p.returncode: raise GateError(p.stderr.decode(errors="replace")[-2000:])
    return p.stdout if binary else p.stdout.decode("utf-8",errors="strict").strip()

def hash_bytes(data): return hashlib.sha256(data).hexdigest()
def in_scope(path, scope):
    return any(path==p or path.startswith(p+"/") for p in scope)

def validate_base(repo, contract):
    if git(repo,"rev-parse",contract.base_sha+"^{commit}")!=contract.base_sha:
        raise GateError("base mismatch")
    for a in contract.acceptance:
        if in_scope(a.path,contract.scope): raise GateError("acceptance overlaps writable scope")
        if hash_bytes(git(repo,"show",contract.base_sha+":"+a.path,binary=True))!=a.sha256:
            raise GateError("acceptance hash mismatch")

def safe_path(root, path):
    root=Path(root).resolve()
    p=root/relative(path)
    if not p.resolve().is_relative_to(root): raise GateError("path escapes worktree")
    if any(x.is_symlink() for x in [p,*p.parents] if x!=root and root in x.parents): raise GateError("symlink forbidden")
    return p

def changed(repo, base, head):
    raw=git(repo,"diff","--name-only","--no-renames","-z",base,head,binary=True)
    return [x.decode() for x in raw.split(b"\0") if x]

def v0(repo, contract, head):
    validate_base(repo,contract)
    if git(repo,"rev-parse",head+"^{commit}")!=head or git(repo,"rev-parse",head+"^")!=contract.base_sha:
        raise GateError("candidate must be one commit directly on base")
    if len(git(repo,"rev-list","--parents","-n","1",head).split())!=2:
        raise GateError("merge candidate forbidden")
    paths=changed(repo,contract.base_sha,head)
    if not paths: raise GateError("empty candidate")
    for path in paths:
        relative(path)
        if path.startswith(("tests/","test/")) or Path(path).name.startswith("test_") or ".test." in Path(path).name: raise GateError("protected test file")
        if not in_scope(path,contract.scope): raise GateError("outside scope: "+path)
        if path.rsplit("/",1)[-1] in {"pyproject.toml","requirements.txt","package.json","bun.lock","Cargo.toml","AGENTS.md"}:
            raise GateError("protected dependency or policy file")
        info=git(repo,"ls-tree",head,"--",path)
        if info and not info.startswith(("100644 ","100755 ")): raise GateError("non-regular file")
    for a in contract.acceptance:
        if hash_bytes(git(repo,"show",head+":"+a.path,binary=True))!=a.sha256:
            raise GateError("acceptance changed")
    return paths

def pytest_run(repo, paths, timeout):
    # Runs trusted local project tests. A worktree is isolation of changes, NOT a process sandbox.
    env=dict(os.environ,PYTHONDONTWRITEBYTECODE="1",PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    p=subprocess.run([sys.executable,"-m","pytest","-q","-p","no:cacheprovider",*paths],cwd=repo,env=env,capture_output=True,stdin=subprocess.DEVNULL,timeout=timeout)
    return p.returncode,(p.stdout+p.stderr).decode(errors="replace")[-8000:]

def verify(repo, contract, head, regression=(), require_red=True):
    paths=v0(repo,contract,head)
    git(repo,"diff","--check",contract.base_sha,head)
    tests=[a.path for a in contract.acceptance]
    log={}
    with tempfile.TemporaryDirectory(prefix="aidford-gates-") as td:
        for name,sha in (("red",contract.base_sha),("green",head)):
            if name=="red" and not require_red: continue
            work=Path(td)/name
            git(repo,"worktree","add","--detach",str(work),sha)
            try:
                code,out=pytest_run(work,tests+list(regression) if name=="green" else tests,contract.timeout_seconds)
                log[name]={"exit":code,"output":out}
                if name=="red" and code!=1: raise GateError("RED must be an actual failed test (exit 1)")
                if name=="green" and code!=0: raise GateError("GREEN/regression failed: "+out[-1800:])
                if git(work,"rev-parse","HEAD")!=sha or git(work,"status","--porcelain","--untracked-files=no"):
                    raise GateError("tests modified tracked files")
            finally: git(repo,"worktree","remove","--force",str(work))
    return {"V0":True,"V1":True,"V2":True,"candidate":head,"changed":paths,"tests":log}

def promote(repo, contract, head):
    if git(repo,"rev-parse","HEAD")!=contract.base_sha or git(repo,"status","--porcelain"):
        raise GateError("owner checkout dirty or base changed")
    v0(repo,contract,head)
    git(repo,"merge","--ff-only",head)
    return git(repo,"rev-parse","HEAD")
