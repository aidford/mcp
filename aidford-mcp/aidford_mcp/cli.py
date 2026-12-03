from __future__ import annotations
import argparse, json, sys, uuid, shutil, os
from pathlib import Path
from aidford_core.contracts import SessionContract
from aidford_core.workspace import Workspace
from aidford_core.gates import git

def server(workspace, session):
    from mcp.server.fastmcp import FastMCP
    mcp=FastMCP("Aidford MCP")
    w=workspace
    def writable():
        if session.role != "worker": raise PermissionError("read-only session")
    def scoped(path):
        if not path.startswith(f"Проекты/{w.project}/"): raise PermissionError("outside project memory")
        return path
    @mcp.tool()
    def memory_brief() -> dict:
        """Start or resume work: current project memory and open contracts."""
        return {"project":w.project,"memory":w.memory.brief(w.project),"cards":w.memory.tasks(w.project),"contracts":[{"id":r["id"],"status":r["status"]} for r in w.state.list()]}
    @mcp.tool()
    def memory_read(path:str,section:str|None=None)->dict:
        """Read project Markdown and its current version."""
        return w.memory.read(scoped(path),section)
    @mcp.tool()
    def memory_search(query:str)->list:
        """Search canonical project notes."""
        return [r for r in w.memory.search(query,50) if r["path"].startswith(f"Проекты/{w.project}/")]
    @mcp.tool()
    def memory_write(path:str,text:str,mode:str="append",version:str|None=None)->dict:
        """Write project notes; replace requires the version obtained by memory_read."""
        writable()
        return w.memory.write(scoped(path),text,mode,session.id,w.project,version)
    @mcp.tool()
    def memory_changes(since:int=0)->list:
        """Read changes with monotonically increasing cursor."""
        return [r for r in w.memory.changes(since) if r["path"].startswith(f"Проекты/{w.project}/")]
    @mcp.tool()
    def memory_handoff(text:str)->dict:
        """Append a compact handoff. Store conclusions and evidence, not secrets or raw logs."""
        writable()
        return w.memory.handoff(w.project,text,session.id)
    @mcp.tool()
    def task_list()->list:
        """List human-readable project cards."""
        return w.memory.tasks(w.project)
    @mcp.tool()
    def task_add(title:str,text:str,column:str="Очередь")->dict:
        """Create a project card, not an approved executable contract."""
        writable()
        return w.memory.task_add(w.project,title,text,session.id,column)
    @mcp.tool()
    def task_claim(path:str)->str:
        """Claim a card for this session."""
        writable()
        w.memory.claim(scoped(path),session.id,w.project)
        return "claimed"
    @mcp.tool()
    def task_release(path:str)->str:
        writable()
        w.memory.release(scoped(path),session.id)
        return "released"
    @mcp.tool()
    def project_files()->list[str]:
        """List permitted committed repository files."""
        return w.list_files()
    @mcp.tool()
    def read_file(path:str,task_id:str|None=None,fence:int|None=None)->dict:
        """Read source and SHA256. Optional task lease selects isolated worktree."""
        return w.read_source(path,task_id,session.id,fence)
    @mcp.tool()
    def contracts()->list:
        """List approved contracts with actual state. Do not infer acceptance."""
        return w.state.list()
    @mcp.tool()
    def claim_contract(task_id:str)->dict:
        """Claim one owner-approved task, returning immutable contract and lease."""
        if session.role!="worker": raise PermissionError("worker only")
        return w.claim(task_id,session)
    @mcp.tool()
    def heartbeat(task_id:str,fence:int)->str:
        """Renew lease before further work."""
        w.state.heartbeat(task_id,session.id,fence,300)
        return "renewed"
    @mcp.tool()
    def context_packet(task_id:str,fence:int,paths:list[str],window:int=8192)->dict:
        """Build bounded context; contract is never truncated."""
        return w.context(task_id,session.id,fence,paths,window)
    @mcp.tool()
    def write_file(task_id:str,fence:int,path:str,text:str,expected_sha256:str|None=None)->dict:
        """Replace a source file only inside leased contract scope. New file requires null hash."""
        if session.role!="worker": raise PermissionError("worker only")
        return w.write_source(task_id,session.id,fence,path,text,expected_sha256)
    @mcp.tool()
    def submit_candidate(task_id:str,fence:int)->dict:
        """Create isolated Git candidate and run actual RED/GREEN and regression gates. Independent local review remains mandatory."""
        if session.role!="worker": raise PermissionError("worker only")
        return w.submit(task_id,session.id,fence)
    @mcp.tool()
    def fail_contract(task_id:str,fence:int,kind:str,detail:str="")->str:
        """Return lease on quota/network/quality failure without claiming success."""
        w.state.fail(task_id,session.id,fence,kind,detail)
        return "recorded"
    return mcp

def args_parser():
    p=argparse.ArgumentParser(prog="aidford-mcp")
    p.add_argument("--repo",required=True)
    p.add_argument("--project",required=True)
    p.add_argument("--data",required=True)
    sub=p.add_subparsers(dest="command",required=True)
    sub.add_parser("init")
    serve=sub.add_parser("serve")
    serve.add_argument("--session",default=None)
    serve.add_argument("--role",choices=["worker","observer"],default="worker")
    serve.add_argument("--provider",default="local-mcp")
    c=sub.add_parser("contract")
    c.add_argument("id"); c.add_argument("--goal",required=True)
    c.add_argument("--scope",action="append",required=True)
    c.add_argument("--test",action="append",required=True)
    c.add_argument("--no-red",action="store_true")
    r=sub.add_parser("review")
    r.add_argument("id"); r.add_argument("sha"); r.add_argument("--reason",required=True); r.add_argument("--reject",action="store_true")
    i=sub.add_parser("integrate"); i.add_argument("id")
    sub.add_parser("status")
    return p

def main(argv=None):
    a=args_parser().parse_args(argv)
    w=Workspace(a.repo,a.project,a.data)
    if a.command=="serve":
        session=SessionContract(id=a.session or ("mcp-"+uuid.uuid4().hex),provider=a.provider,project=w.project,role=a.role)
        w.state.register(session)
        server(w,session).run(transport="stdio")
        return
    if a.command=="init":
        w.init_notes()
        result={"project":w.project,"repo":str(w.repo),"notes":str(w.memory.root),"status":"initialized"}
    elif a.command=="contract": result=w.contract(a.id,a.goal,a.scope,a.test,not a.no_red).model_dump()
    elif a.command=="review": w.review(a.id,a.sha,a.reason,not a.reject); result=w.state.get(a.id)
    elif a.command=="integrate": result={"integrated_sha":w.integrate(a.id)}
    else: result={"tasks":w.state.list(),"sessions":w.state.sessions(),"events":w.state.events()}
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=="__main__": main()
