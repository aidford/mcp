from __future__ import annotations
import argparse, json, sys, uuid, shutil, os
from pathlib import Path
from aidford_core.contracts import SessionContract
from aidford_core.workspace import Workspace
from aidford_core.gates import git

def server(workspace, session, port=8000):
    from mcp.server.fastmcp import FastMCP
    mcp=FastMCP("Aidford MCP",host="127.0.0.1",port=port)
    w=workspace
    from aidford_core.jobs import CandidateJobs
    jobs=CandidateJobs(w,session.id)
    from aidford_core.proposals import Proposals, DraftTest
    proposals=Proposals(w)
    if session.role=="worker":jobs.recover()
    def writable():
        if session.role != "worker": raise PermissionError("read-only session")
    def scoped(path):
        if not path.startswith(f"Проекты/{w.project}/"): raise PermissionError("outside project memory")
        return path
    @mcp.tool()
    def session_ping()->dict:
        """Confirm this session is connected. Heartbeat is evidence, not a claim of active work."""
        w.state.register(session)
        return {"session":session.model_dump(),"status":"confirmed"}
    @mcp.tool()
    def session_events(since:int=0)->dict:
        """Read actual workspace events in pages of 100; use next_since for subsequent calls."""
        if since<0:raise ValueError("negative cursor")
        rows=w.state.events(since)
        return {"events":rows,"next_since":rows[-1]["seq"] if rows else since,"possibly_more":len(rows)==100}
    @mcp.tool()
    def session_registry()->list:
        """Show last confirmed contact for each session, not inferred online status."""
        return w.state.sessions()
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
    def memory_list()->list:
        """List allowed notes and current versions."""
        return w.memory.list(w.project)
    @mcp.tool()
    def memory_graph()->list:
        """Return explicit links from the project's Markdown notes."""
        return w.memory.graph(w.project)
    @mcp.tool()
    def task_move(path:str,column:str,version:str)->dict:
        """Move a project card using its current version."""
        writable()
        return w.memory.task_move(scoped(path),column,session.id,w.project,version)
    @mcp.tool()
    def task_set(path:str,property:str,value:str|int|list[str]|None,version:str)->dict:
        """Update due, pos or tags of a card; reject stale versions."""
        writable()
        return w.memory.task_set(scoped(path),property,value,session.id,w.project,version)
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
    def propose_contract(task_id:str,goal:str,scope:list[str],existing_tests:list[str]|None=None,draft_tests:list[dict[str,str]]|None=None)->dict:
        """Propose a scoped coding task and optional new pytest files. Only local owner approval makes it executable."""
        writable()
        return proposals.create(task_id,goal,scope,existing_tests or [],[DraftTest.model_validate(t) for t in draft_tests or []],session.id)
    @mcp.tool()
    def list_proposals()->list:
        """List pending owner decisions and exact approval digests."""
        return proposals.list()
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
    def start_candidate(task_id:str,fence:int)->dict:
        """Start local verification without blocking a short MCP request. Poll candidate_status."""
        writable()
        return jobs.start(task_id,fence)
    @mcp.tool()
    def candidate_status(job_id:str)->dict:
        """Get actual local candidate job status, including evidence when finished."""
        jobs.recover()
        return jobs.status(job_id)
    @mcp.tool()
    def fail_contract(task_id:str,fence:int,kind:str,detail:str="")->str:
        """Return lease on quota/network/quality failure without claiming success."""
        w.state.fail(task_id,session.id,fence,kind,detail)
        return "recorded"
    @mcp.tool()
    def checkpoint(task_id:str,fence:int,summary:str,artifacts:list[str]|None=None)->dict:
        """Save a compact recovery checkpoint for the current lease. No raw logs."""
        writable()
        return w.state.checkpoint(task_id,session.id,fence,summary,artifacts or [])
    @mcp.tool()
    def project_index_status()->dict:
        """Report the Git revision indexed and whether it is current."""
        from aidford_core.dna import ProjectIndex
        return ProjectIndex(w).status()
    @mcp.tool()
    def project_search(query:str,limit:int=10)->list:
        """Search previously indexed source facts with revision provenance."""
        from aidford_core.dna import ProjectIndex
        return ProjectIndex(w).search(query,limit)
    @mcp.tool()
    def project_impact(path:str)->dict:
        """Show static Python import candidates, not a complete call graph."""
        from aidford_core.dna import ProjectIndex
        return ProjectIndex(w).impact(path)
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
    serve.add_argument("--transport",choices=["stdio","streamable-http"],default="stdio")
    serve.add_argument("--port",type=int,default=8000)
    c=sub.add_parser("contract")
    c.add_argument("id"); c.add_argument("--goal",required=True)
    c.add_argument("--scope",action="append",required=True)
    c.add_argument("--test",action="append",required=True)
    c.add_argument("--no-red",action="store_true")
    r=sub.add_parser("review")
    r.add_argument("id"); r.add_argument("sha"); r.add_argument("--reason",required=True); r.add_argument("--reject",action="store_true")
    i=sub.add_parser("integrate"); i.add_argument("id")
    sub.add_parser("status")
    sub.add_parser("index")
    sub.add_parser("proposals")
    q=sub.add_parser("proposal"); q.add_argument("id")
    q=sub.add_parser("approve"); q.add_argument("id"); q.add_argument("digest")
    return p

def main(argv=None):
    a=args_parser().parse_args(argv)
    w=Workspace(a.repo,a.project,a.data)
    if a.command=="serve":
        session=SessionContract(id=a.session or ("mcp-"+uuid.uuid4().hex),provider=a.provider,project=w.project,role=a.role)
        w.state.register(session)
        mcp=server(w,session,a.port)
        if a.transport=="stdio":
            mcp.run(transport="stdio")
        else:
            from .transport import serve_local_http
            serve_local_http(mcp,a.port)
        return
    if a.command=="init":
        w.init_notes()
        result={"project":w.project,"repo":str(w.repo),"notes":str(w.memory.root),"status":"initialized"}
    elif a.command in {"proposals","proposal","approve"}:
        from aidford_core.proposals import Proposals
        proposals=Proposals(w)
        if a.command=="proposals":result=proposals.list()
        elif a.command=="proposal":result=proposals.get(a.id)
        else:result=proposals.approve(a.id,a.digest)
    elif a.command=="index":
        from aidford_core.dna import ProjectIndex
        result=ProjectIndex(w).refresh()
    elif a.command=="contract": result=w.contract(a.id,a.goal,a.scope,a.test,not a.no_red).model_dump()
    elif a.command=="review": w.review(a.id,a.sha,a.reason,not a.reject); result=w.state.get(a.id)
    elif a.command=="integrate": result={"integrated_sha":w.integrate(a.id)}
    else: result={"tasks":w.state.list(),"sessions":w.state.sessions(),"events":w.state.events()}
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=="__main__": main()
