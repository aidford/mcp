"""First-run setup on one computer: find the project, prepare its data folder, print the Claude connection.

Nothing outside the data folder is changed. The connection commands are printed, not run, so the
owner sees what is added to Claude.
"""
from __future__ import annotations
import json, os, re, shutil, subprocess, sys
from pathlib import Path
from .process import background_process_options

HOME=".aidford-mcp"
class SetupError(RuntimeError): pass

def _git(folder,*args):
    if not shutil.which("git"):raise SetupError("Git is not installed or not on PATH")
    p=subprocess.run(["git","-C",str(folder),*args],capture_output=True,stdin=subprocess.DEVNULL,timeout=45,**background_process_options())
    return p.stdout.decode("utf-8",errors="replace").strip() if p.returncode==0 else None

def locate(repo=None,project=None,data=None,create=False):
    """(repo, project, data) with defaults: the Git project you are in, its folder name, ~/.aidford-mcp/<project>."""
    if repo is None:
        repo=_git(Path.cwd(),"rev-parse","--show-toplevel")
        if not repo:raise SetupError("not inside a Git project: go to its folder or pass --repo")
    repo=Path(repo).expanduser().resolve()
    project=project or re.sub(r'[\\/:*?"<>|]',"-",repo.name)
    data=Path(data).expanduser().resolve() if data else Path.home()/HOME/project
    if not create and not (data/"workspace.json").is_file():
        raise SetupError(f"{project} is not set up yet: run 'aidford-mcp setup' in its folder")
    identity=data/"workspace.json"
    if identity.is_file():
        known=json.loads(identity.read_text(encoding="utf8"))
        if known!={"repo":str(repo),"project":project}:
            raise SetupError(f"{data} already belongs to {known.get('repo')}; pass another --project name")
    return repo,project,data

def command():
    """How Claude starts this program: the installed script by its full path, or this interpreter."""
    name="aidford-mcp.exe" if os.name=="nt" else "aidford-mcp"
    found=shutil.which("aidford-mcp") or next((str(p) for p in (Path(sys.executable).with_name(name),) if p.is_file()),None)
    return [str(Path(found).absolute())] if found else [sys.executable,"-m","aidford_mcp.cli"]

def _has_pytest(python):
    try:p=subprocess.run([str(python),"-I","-c","import pytest"],capture_output=True,stdin=subprocess.DEVNULL,timeout=60,**background_process_options())
    except (OSError,subprocess.TimeoutExpired):return False
    return p.returncode==0

def find_test_python(repo,chosen=None):
    """(interpreter or None, note). The project's own virtual environment runs its tests when it has pytest."""
    if chosen:
        python=Path(chosen).expanduser().absolute()
        if not _has_pytest(python):raise SetupError(f"{python} does not start or has no pytest installed")
        return str(python),None
    for folder in (".venv","venv"):
        python=repo/folder/("Scripts/python.exe" if os.name=="nt" else "bin/python")
        if python.is_file():
            if _has_pytest(python):return str(python),None
            return None,f"{folder} has no pytest, so tests that import the project's packages will fail. Install pytest there and run setup again."
    return None,None

def _shell(args):
    if os.name=="nt":return " ".join('"'+a+'"' if re.search(r"[\s&()^;,]",a) else a for a in args)
    import shlex
    return shlex.join(args)

def setup(w,test_python=None):
    if _git(w.repo,"rev-parse","--verify","HEAD") is None:raise SetupError("the Git project has no commit yet: make the first one")
    python,note=find_test_python(w.repo,test_python)
    from .local.dna import ProjectIndex
    w.init_notes();index=ProjectIndex(w).refresh()
    env={"AIDFORD_MCP_TEST_PYTHON":python} if python else {}
    base=[*command(),"--repo",str(w.repo),"--project",w.project,"--data",str(w.data)]
    def entry(role):return {"command":base[0],"args":[*base[1:],"serve","--role",role],"env":env}
    worker=w.data/"claude-worker.json";reviewer=w.data/"claude-reviewer.json"
    worker.write_text(json.dumps({"mcpServers":{"aidford":entry("worker")}},ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    reviewer.write_text(json.dumps({"mcpServers":{"aidford-review":entry("reviewer")}},ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    add=["claude","mcp","add","aidford","--scope","local"]
    for k,v in env.items():add+=["-e",f"{k}={v}"]
    add+=["--",*base,"serve"]
    lines=[f"Project:  {w.project}",f"Code:     {w.repo}",f"Memory:   {w.data}",f"Indexed:  {index['added']+index['updated']+index['unchanged']} files",
           f"Tests:    {python or 'the pytest that came with aidford-mcp'}"]
    if note:lines.append("Note:     "+note)
    if sys.platform.startswith("linux"):
        from .local.gates import SandboxUnavailable,sandbox_kind
        try:sandbox_kind()
        except SandboxUnavailable as e:lines.append(f"Missing:  {e}. Memory works now; verified tasks need it.")
    lines+=["","Connect Claude Code (run in the project folder):","  "+_shell(add),"",
            f"Connect Claude Desktop: copy the \"aidford\" entry of {worker}",
            "into \"mcpServers\" of its configuration file, then restart it.","",
            "Second session that accepts finished work, kept apart from the one that writes it:",
            "  "+_shell(["claude","--strict-mcp-config","--mcp-config",str(reviewer)])]
    return "\n".join(lines)
