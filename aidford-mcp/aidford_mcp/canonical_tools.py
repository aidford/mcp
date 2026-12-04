"""Explicit canonical project/card tools for the owner MCP."""
import hashlib,json,time
from pathlib import Path

def actor(g,project,chat_id):
    if not g.trusted or not chat_id or not isinstance(chat_id,str):raise PermissionError("trusted worker and stable chat id required")
    if hasattr(g,"register_chat"):return g.register_chat(project,chat_id).id
    from .gateway import ID,digest
    if not ID.fullmatch(chat_id):raise ValueError("stable chat id")
    w=g.workspace(project);s=g.session.model_copy(update={"id":"chat-"+digest([project,chat_id])[:32],"project":project,"provider":"chatgpt"})
    w.state.register(s);return s.id

def bound_run(g,project,path,version,chat_id,job_id,commands,shell,timeout,parallel=False):
    a=g.authority
    if a is None:raise PermissionError("canonical authority not configured")
    who=actor(g,project,chat_id)
    b=a.job_binding(project,path,version,who)
    if not b.get("lease_id"):raise PermissionError("fenced lease required; update Projects")
    return g.runtime(project).start(job_id,commands,shell,timeout,parallel,actor=who,task_binding=b)

def job_evidence(g,project,path,version,chat_id,job_ids,command_id,submit=False):
    a=g.authority;who=actor(g,project,chat_id)
    b=a.job_binding(project,path,version,who)
    if not job_ids or len(job_ids)>30:raise ValueError("provide real job IDs")
    runtime=g.runtime(project);rows=[]
    for id in dict.fromkeys(job_ids):
        row=runtime.row(id);spec=json.loads(row["spec"]);saved=spec.get("task_binding") or {}
        for k in ("project","space","card_path","card_id","actor","lease_id","policy_digest"):
            if b[k]!=saved.get(k):raise PermissionError("job belongs to another card or lease")
        status=runtime.status(id)
        if status["state"] in ("queued","running","unknown"):raise ValueError("job outcome not confirmed")
        rows.append({"job_id":id,"state":status["state"],"exit_code":status["exit_code"],"last_confirmed":status["last_confirmed"]})
    if submit and any(r["state"]!="succeeded" or r["exit_code"]!=0 for r in rows):raise ValueError("unsuccessful job cannot submit success")
    text=json.dumps({"kind":"mcp-job-evidence","jobs":rows},ensure_ascii=False,sort_keys=True)
    return a.command(project,path,version,"submit" if submit else "checkpoint",{"result" if submit else "text":text},who,command_id)

def register(mcp,g):
    if g.authority is None:return
    @mcp.tool()
    def aidford_memory(project:str,operation:str,path:str|None=None,text:str|None=None,mode:str="append",version:str|None=None,query:str="",section:str|None=None)->dict:
        """Read and write project notes in the canonical Core only; explicit project required. Use aidford_card for task changes."""
        a=g.authority;binding=a.binding(project)
        if operation=="list":result=a.list(project)
        elif operation=="brief":result=a.brief(project)
        elif operation=="search":result=a.search(project,query)
        elif operation=="read":result=a.read(project,path,section)
        elif operation=="write":
            if not g.trusted:raise PermissionError("trusted worker only")
            result=a.write(project,path,text,mode,version)
        elif operation=="handoff":
            if not g.trusted:raise PermissionError("trusted worker only")
            result=a.handoff(project,text)
        else:raise ValueError("unknown memory operation")
        return {"binding":binding,"result":result}
    @mcp.tool()
    def aidford_card(project:str,path:str,operation:str="get",chat_id:str|None=None,version:str|None=None,action:str|None=None,data:dict|None=None,command_id:str|None=None)->dict:
        """Read or transition the exact canonical Projects card. Mutations require a registered chat, current version, command ID and FSM lease."""
        a=g.authority
        if operation=="get":return a.card(project,path)
        if operation=="command":
            if not version or not command_id or not action:raise ValueError("version/action/command_id required")
            return a.command(project,path,version,action,data or {},actor(g,project,chat_id),command_id)
        raise ValueError("unknown card operation")
    @mcp.tool()
    def aidford_run_task(project:str,path:str,version:str,chat_id:str,job_id:str,command:str,shell:str="powershell",timeout:int=600,parallel:bool=False)->dict:
        """Execute an owner-authorized job explicitly bound to the canonical card and live executor lease."""
        return bound_run(g,project,path,version,chat_id,job_id,[command],shell,timeout,parallel)
    @mcp.tool()
    def aidford_report_task(project:str,path:str,version:str,chat_id:str,job_ids:list[str],command_id:str,submit:bool=False)->dict:
        """Record observed terminal job results on the same canonical card; submit requires successful exit codes and still needs independent acceptance."""
        return job_evidence(g,project,path,version,chat_id,job_ids,command_id,submit)
