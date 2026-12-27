from __future__ import annotations
import hashlib, json, subprocess, tempfile, sys, os, xml.etree.ElementTree as ET
from pathlib import Path
from ..process import background_process_options
from .contracts import relative

class GateError(RuntimeError): pass
class SandboxUnavailable(GateError):
    """Model-written code must not run here: the required process sandbox cannot start."""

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

# Acceptance and regression tests are model-written code, and a prompt injection
# in card or repository text can reach them. They never see the caller's keys,
# network or files. Linux: bubblewrap, required, and a missing or broken one
# fails closed. Elsewhere there is no process sandbox, only the scrubbed
# environment, and verify() says so.
LINUX=sys.platform.startswith("linux")
BWRAP="bwrap"
NO_SANDBOX="no process sandbox"
BWRAP_DIRS=("/usr/bin","/bin","/usr/sbin","/usr/local/bin")  # never the caller's PATH (~/.local/bin is writable)
SYSTEM_LINKS=("/bin","/sbin","/lib","/lib32","/lib64","/libx32")
# What the interpreter, the dynamic linker and name lookup of localhost need;
# never all of /etc, which can hold service credentials.
ETC=("ld.so.cache","ld.so.conf","ld.so.conf.d","alternatives","localtime","passwd","group","nsswitch.conf","hosts",
     "ssl/certs","ssl/openssl.cnf","python3")
KEEP_ENV=("PATH","LANG","LC_ALL","LD_LIBRARY_PATH","PYTHONUTF8","PYTHONIOENCODING")
KEEP_ENV_WINDOWS=("SYSTEMROOT","WINDIR","COMSPEC","PATHEXT","PROCESSOR_ARCHITECTURE")
SANDBOX_HOME="/tmp/home"
REPORT_BYTES=32*1024*1024
TEST_PYTHON="AIDFORD_MCP_TEST_PYTHON"
_ready={}  # (bwrap path, interpreter) -> whether /proc mounts; only a sandbox that started is remembered
_probed={}  # owner-configured interpreter -> (version, directories it needs)

def runner_python():
    """The interpreter that runs the tests: the project's own one when the owner names it, else this one."""
    return os.path.abspath(os.path.expanduser(os.environ[TEST_PYTHON])) if os.environ.get(TEST_PYTHON) else sys.executable

def _interpreter():
    """(version "3.x", its prefixes) of runner_python()."""
    python=runner_python()
    if python==sys.executable:
        return "%d.%d"%sys.version_info[:2],(sys.prefix,sys.exec_prefix,sys.base_prefix,sys.base_exec_prefix)
    if python not in _probed:
        code="import json,sys;import pytest;print(json.dumps(['%d.%d'%sys.version_info[:2],[sys.prefix,sys.exec_prefix,sys.base_prefix,sys.base_exec_prefix]]))"
        try:p=subprocess.run([python,"-I","-c",code],capture_output=True,stdin=subprocess.DEVNULL,timeout=60,**background_process_options())
        except (OSError,subprocess.TimeoutExpired) as e:raise GateError(TEST_PYTHON+" does not start: "+python) from e
        if p.returncode:raise GateError(TEST_PYTHON+" cannot import pytest: "+python+": "+p.stderr.decode(errors="replace").strip()[-300:])
        version,prefixes=json.loads(p.stdout)
        _probed[python]=(version,tuple(prefixes))
    return _probed[python]

def sandbox_env(home, tmp):
    """The whole environment of a test run: no Aidford credentials, tokens, SSH or Git settings.
    PATH, locale, the loader path and the interpreter's own switches only; HOME and TMPDIR are fresh."""
    keep=KEEP_ENV+(KEEP_ENV_WINDOWS if os.name=="nt" else ())
    env={k:os.environ[k] for k in keep if k in os.environ}
    env.update(HOME=str(home),TMPDIR=str(tmp),PYTHONDONTWRITEBYTECODE="1",PYTHONNOUSERSITE="1",PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    if os.name=="nt":env.update(USERPROFILE=str(home),TEMP=str(tmp),TMP=str(tmp))
    return env

def find_bwrap():
    """bubblewrap from a system directory, root-owned and not writable by group or others; else None."""
    for d in BWRAP_DIRS:
        p=os.path.join(d,"bwrap")
        try:st=os.stat(p)
        except OSError:continue
        if st.st_uid==0 and not st.st_mode&0o022 and os.access(p,os.X_OK):return p
    return None

def _homes():
    homes={os.path.realpath(os.path.expanduser("~"))}
    try:
        import pwd
        homes.add(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))
    except (ImportError,KeyError,AttributeError):pass
    return homes

def _exposes(path):
    """Binding path would show the whole system or the caller's home (credentials, SSH keys)."""
    path=os.path.realpath(path)
    return path=="/" or any(h==path or h.startswith(path.rstrip("/")+"/") for h in _homes())

def _python_roots():
    """{path in the sandbox: real path} of the interpreter's own directories (a venv and its base) outside /usr."""
    roots={}
    for p in sorted({*_interpreter()[1],os.path.dirname(runner_python())},key=len):
        real=os.path.realpath(p)
        for dest in dict.fromkeys((os.path.abspath(p),real)):
            if not any(dest==r or dest.startswith(r.rstrip("/")+"/") for r in ("/usr",*roots)):roots[dest]=real
    return roots

def bwrap_argv(bwrap, work, scratch, proc=True):
    """bubblewrap around one test run, up to "--": no network, IPC or host processes, system and
    Python read-only, writable only work and scratch, a fresh tmpfs HOME and /tmp. work/.git stays
    read-only, so the caller's later Git commands in work read the repository's own configuration,
    not one the tests wrote. Nothing of the caller's home, other /etc files or /var/lib is bound."""
    work,scratch=os.path.realpath(work),os.path.realpath(scratch)
    roots=_python_roots()
    for p in (work,scratch,*roots.values()):
        if _exposes(p):raise SandboxUnavailable("sandbox unavailable: refusing to expose "+p)
    a=[bwrap,"--die-with-parent","--new-session","--unshare-user","--unshare-ipc","--unshare-pid","--unshare-net",
       "--unshare-uts","--unshare-cgroup-try","--ro-bind","/usr","/usr"]
    for d in SYSTEM_LINKS:
        if os.path.islink(d):a+=["--symlink",os.readlink(d),d]
        elif os.path.isdir(d):a+=["--ro-bind",d,d]
    for name in (*ETC,"python"+_interpreter()[0]):a+=["--ro-bind-try","/etc/"+name,"/etc/"+name]
    a+=["--dev","/dev",*(["--proc","/proc"] if proc else []),"--tmpfs","/tmp","--dir",SANDBOX_HOME]
    for dest,real in roots.items():a+=["--ro-bind",real,dest]
    a+=["--bind",scratch,scratch,"--bind",work,work]
    dot_git=os.path.join(work,".git")
    if os.path.islink(dot_git):raise GateError("symlink forbidden")
    if os.path.lexists(dot_git):a+=["--ro-bind",dot_git,dot_git]
    return a+["--chdir",work,"--"]

def _bwrap():
    """(bwrap path, mount /proc) of a sandbox that starts here, or SandboxUnavailable."""
    bwrap=find_bwrap()
    if not bwrap:raise SandboxUnavailable("sandbox unavailable: install bubblewrap (apt install bubblewrap)")
    key=(bwrap,runner_python())
    if key not in _ready:
        errors=[]
        with tempfile.TemporaryDirectory(prefix="aidford-sandbox-") as td:
            # A fresh /proc cannot be mounted under systemd's ProtectKernelTunables; the sandbox then has none.
            for proc in (True,False):
                try:p=subprocess.run([*bwrap_argv(bwrap,td,td,proc),key[1],"-c","pass"],cwd=td,env=sandbox_env(SANDBOX_HOME,"/tmp"),
                                     capture_output=True,stdin=subprocess.DEVNULL,timeout=60)
                except (OSError,subprocess.TimeoutExpired) as e:errors.append(type(e).__name__);continue
                if p.returncode==0:_ready[key]=proc;break
                errors.append(p.stderr.decode(errors="replace").strip()[-300:] or "exit "+str(p.returncode))
        if key not in _ready:raise SandboxUnavailable("sandbox unavailable: bwrap cannot start: "+"; ".join(dict.fromkeys(errors)))
    return bwrap,_ready[key]

def sandbox_kind():
    """"bwrap" on Linux, where the sandbox is required and starts; "no process sandbox" elsewhere.
    On Linux a missing or broken bubblewrap raises SandboxUnavailable: no model code runs."""
    if not LINUX:return NO_SANDBOX
    _bwrap()
    return BWRAP

def pytest_run(repo, paths, timeout):
    """(exit code, output tail, junit cases) of pytest in repo, run as sandbox_kind() says."""
    repo=Path(repo).resolve()
    _interpreter()  # a wrong configured interpreter is a gate error on every system
    bwrap=_bwrap() if LINUX else None
    with tempfile.TemporaryDirectory(prefix="aidford-junit-",ignore_cleanup_errors=True) as td:
        scratch=Path(td).resolve()
        report=scratch/"report.xml"
        argv=[runner_python(),"-m","pytest","-q","-p","no:cacheprovider","--junitxml="+str(report),*paths]
        if bwrap:
            argv=[*bwrap_argv(bwrap[0],repo,scratch,bwrap[1]),*argv]
            env=sandbox_env(SANDBOX_HOME,"/tmp")
        else:
            (scratch/"home").mkdir();(scratch/"tmp").mkdir()
            env=sandbox_env(scratch/"home",scratch/"tmp")
        p=subprocess.run(argv,cwd=repo,env=env,capture_output=True,stdin=subprocess.DEVNULL,timeout=timeout,**background_process_options())
        cases={}
        if report.is_symlink() or report.is_file() and report.stat().st_size>REPORT_BYTES:raise GateError("invalid test report")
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
    sandbox=sandbox_kind()  # fails closed before any worktree or test run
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
    return {"V0":True,"V1":True,"V2":True,"candidate":head,"changed":paths,"tests":log,"sandbox":sandbox}

def promote(repo, contract, head):
    if git(repo,"rev-parse","HEAD")!=contract.base_sha or git(repo,"status","--porcelain"):
        raise GateError("owner checkout dirty or base changed")
    v0(repo,contract,head)
    git(repo,"merge","--ff-only",head)
    return git(repo,"rev-parse","HEAD")
