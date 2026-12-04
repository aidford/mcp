from __future__ import annotations
import hashlib, subprocess, tempfile, sys, os, xml.etree.ElementTree as ET
from pathlib import Path
from .contracts import TaskContract, relative

class GateError(RuntimeError): pass

def background_process_options():
    """Keep Windows console subprocesses off the desktop without changing their I/O."""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}

def background_python():
    if os.name == "nt":
        windowless = Path(sys.executable).with_name("pythonw.exe")
        if windowless.is_file():
            return str(windowless)
    return sys.executable

def git(repo, *args, binary=False, timeout=45):
    p=subprocess.run(["git","-C",str(repo),*args],capture_output=True,stdin=subprocess.DEVNULL,timeout=timeout,**background_process_options())
    if p.returncode: raise GateError(p.stderr.decode(errors="replace")[-2000:])
    return p.stdout if binary else p.stdout.decode("utf-8",errors="strict").strip()

def hash_bytes(data): return hashlib.sha256(data).hexdigest()
def in_scope(path, scope):
    return any(path==p or path.startswith(p+"/") for p in scope)

def protected(path):
    parts=path.casefold().split("/")
    name=parts[-1]
    return any(x in {"tests","test","__tests__"} for x in parts[:-1]) or name.startswith("test_") or name.endswith(("_test.py",".test.ts",".test.js",".spec.ts",".spec.js")) or name in {
        "conftest.py","pytest.ini","setup.cfg","tox.ini","pyproject.toml","requirements.txt","package.json","bun.lock","package-lock.json","cargo.toml","agents.md"}

def validate_base(repo, contract):
    if git(repo,"rev-parse",contract.base_sha+"^{commit}")!=contract.base_sha:
        raise GateError("base mismatch")
    for a in contract.acceptance:
        if in_scope(a.path.casefold(),tuple(s.casefold() for s in contract.scope)): raise GateError("acceptance overlaps writable scope")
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
        if protected(path): raise GateError("protected test or build-policy file")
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
    # Tests run as the local user, not in a process sandbox.
    env=dict(os.environ,PYTHONDONTWRITEBYTECODE="1",PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    with tempfile.TemporaryDirectory(prefix="aidford-junit-") as td:
        report=Path(td)/"report.xml"
        p=subprocess.run([background_python(),"-m","pytest","-q","-p","no:cacheprovider","--junitxml="+str(report),*paths],cwd=repo,env=env,capture_output=True,stdin=subprocess.DEVNULL,timeout=timeout,**background_process_options())
        cases={}
        if report.is_file():
            try:
                for case in ET.parse(report).getroot().iter("testcase"):
                    id=(case.get("classname",""),case.get("name",""))
                    state="pass"
                    for kind in ("failure","error","skipped"):
                        if case.find(kind) is not None:state=kind;break
                    if id in cases and cases[id]!=state:raise GateError("inconsistent test results")
                    cases[id]=state
            except ET.ParseError as e:raise GateError("invalid test report") from e
        return p.returncode,(p.stdout+p.stderr).decode(errors="replace")[-8000:],cases

def verify(repo, contract, head, regression=(), require_red=True):
    paths=v0(repo,contract,head)
    git(repo,"diff","--check",contract.base_sha,head)
    tests=[a.path for a in contract.acceptance]
    log={};red_cases={}
    with tempfile.TemporaryDirectory(prefix="aidford-gates-") as td:
        for name,sha in (("red",contract.base_sha),("green",head)):
            if name=="red" and not require_red:continue
            work=Path(td)/name
            git(repo,"worktree","add","--detach",str(work),sha)
            try:
                code,out,cases=pytest_run(work,tests,contract.timeout_seconds)
                log[name]={"exit":code,"output":out,"cases":len(cases),"passed":sum(v=="pass" for v in cases.values()),"failed":sum(v=="failure" for v in cases.values()),"skipped":sum(v=="skipped" for v in cases.values())}
                if name=="red":
                    if code!=1 or not any(v=="failure" for v in cases.values()):raise GateError("RED must include an actual failed test")
                    red_cases=cases
                else:
                    if code!=0 or not cases or any(v!="pass" for v in cases.values()):raise GateError("GREEN must run and pass every acceptance case: "+out[-1800:])
                    if red_cases and not set(red_cases)<=set(cases):raise GateError("acceptance cases disappeared")
                    # Run the regression suite only if it includes other tracked tests.
                    additional=[]
                    for entry in regression:
                        tracked=git(work,"ls-files","-z","--",entry,binary=True).split(b"\0")
                        if any(x and x.decode() not in tests and (Path(x.decode()).name.startswith("test_") or x.decode().endswith("_test.py")) for x in tracked):additional.append(entry)
                    if additional:
                        rc,output,all_cases=pytest_run(work,additional,contract.timeout_seconds)
                        log["regression"]={"exit":rc,"output":output,"cases":len(all_cases)}
                        if rc or not all_cases:raise GateError("regression failed: "+output[-1800:])
                if git(work,"rev-parse","HEAD")!=sha or git(work,"status","--porcelain","--untracked-files=no"):
                    raise GateError("tests modified tracked files")
            finally:git(repo,"worktree","remove","--force",str(work))
    return {"V0":True,"V1":True,"V2":True,"candidate":head,"changed":paths,"tests":log}

def promote(repo, contract, head):
    if git(repo,"rev-parse","HEAD")!=contract.base_sha or git(repo,"status","--porcelain"):
        raise GateError("owner checkout dirty or base changed")
    v0(repo,contract,head)
    git(repo,"merge","--ff-only",head)
    return git(repo,"rev-parse","HEAD")
