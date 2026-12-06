"""Explicit canonical project/card tools for the owner MCP."""
import hashlib,json,time
from pathlib import Path

def actor(g,project,chat_id=None):
    """Caller labels are not credentials. Use the host-bound session identity."""
    if not g.trusted:raise PermissionError("trusted worker required")
    g.workspace(project)
    who=g.session.id
    if chat_id is not None and chat_id!=who:
        raise PermissionError("caller cannot select another executor identity")
    if g.authority is None:raise PermissionError("canonical authority required")
    if g.authority.remote:
        if not getattr(g,"explicit_session",False):
            raise PermissionError("administrator-bound session required")
        # Profile must be explicitly provisioned, not derived from chat input.
        g.authority.tracker(project,who)
    return who

def bound_run(g,project,path,version,chat_id,job_id,commands,shell,timeout,parallel=False):
    a=g.authority
    if a is None:raise PermissionError("canonical authority not configured")
    who=actor(g,project,chat_id)
    b=a.job_binding(project,path,version,who)
    if not b.get("lease_id"):raise PermissionError("fenced lease required; update Projects")
    return g.runtime(project).start(job_id,commands,shell,timeout,parallel,actor=who,task_binding=b)

def report_material(summary=None,next_steps=None,references=None):
    """Bound model-reported material separately from observed runtime evidence."""
    from .gateway import redact
    out={}
    if summary is not None:
        if not isinstance(summary,str) or not summary.strip() or len(summary)>4000:
            raise ValueError("report summary must be nonempty and at most 4000 characters")
        out["summary"]=redact(summary)
    for name,items in (("next_steps",next_steps),("reported_references",references)):
        if items is None:continue
        if not isinstance(items,list) or len(items)>20 or any(
            not isinstance(item,str) or not item.strip() or len(item)>500 for item in items):
            raise ValueError("report lists require up to 20 nonempty strings of at most 500 characters")
        out[name]=[redact(item) for item in items]
    return out

def job_evidence(g,project,path,version,chat_id,job_ids,command_id,submit=False,
                 summary=None,next_steps=None,references=None):
    a=g.authority;who=actor(g,project,chat_id)
    material=report_material(summary,next_steps,references)
    if not job_ids or len(job_ids)>30:raise ValueError("provide real job IDs")
    action="submit" if submit else "checkpoint"
    # A lost response can leave a successful submit with no live lease.
    # Only a confirmed, matching Core receipt permits reconciliation.
    try:receipt=a.receipt(project,path,command_id,who)
    except FileNotFoundError:receipt=None
    if receipt is not None:
        if (receipt.get("actor"),receipt.get("role"),receipt.get("action"))!=(who,"bot",action):
            raise ValueError("receipt identity or action mismatch")
        b={**a.binding(project),"card_path":path,"card_id":receipt["task_id"],
           "actor":who,"policy_digest":a.digest}
    else:
        b=a.job_binding(project,path,version,who)
    runtime=g.runtime(project);rows=[]
    for id in dict.fromkeys(job_ids):
        row=runtime.row(id);spec=json.loads(row["spec"]);saved=spec.get("task_binding") or {}
        if receipt is not None and "lease_id" not in b:b["lease_id"]=saved.get("lease_id")
        if not b.get("lease_id"):raise PermissionError("missing job binding lease")
        for k in ("project","space","path","registry_id","authority_epoch","source",
                  "card_path","card_id","actor","lease_id","policy_digest"):
            if k not in saved or b[k]!=saved[k]:raise PermissionError("job binding belongs to another authority, card or lease")
        status=runtime.status(id)
        if status["state"] not in {"succeeded","failed","cancelled","timed_out"}:
            raise ValueError("job outcome not confirmed")
        rows.append({"job_id":id,"state":status["state"],"exit_code":status["exit_code"],"last_confirmed":status["last_confirmed"]})
    if submit and any(r["state"]!="succeeded" or r["exit_code"]!=0 for r in rows):raise ValueError("unsuccessful job cannot submit success")
    text=json.dumps({"kind":"mcp-job-evidence","jobs":rows,**material},ensure_ascii=False,sort_keys=True)
    data={"result" if submit else "text":text}
    if receipt is not None:
        # Core's receipt signature binds exact action, payload, role and actor.
        # Reconciliation is read-only: do not send a new transition.
        signature=hashlib.sha256(json.dumps([action,data,"bot",who],sort_keys=True).encode()).hexdigest()
        if receipt.get("signature")!=signature:raise ValueError("receipt payload mismatch")
        card=a.executor_card(project,path,who)
        if card["id"]!=receipt["task_id"]:raise PermissionError("receipt card identity changed")
        return card
    return a.command(project,path,version,action,data,who,command_id)

def resume_card(g,project,path,offset=0,limit=20):
    """Read Core's current task and local observations, never acquire a lease."""
    if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=100:
        raise ValueError("invalid job page")
    a=g.authority;g.workspace(project)
    binding=a.binding(project)
    card=a.card(project,path)
    if card["space"]!=binding["space"] or card["path"]!=path:
        raise PermissionError("canonical card identity mismatch")
    ready=a.readiness(project,path,card["version"],card["id"])
    events=card.get("events") or []
    last=events[-1]["id"] if events else card.get("creation_command_id")
    jobs=None
    if g.trusted:
        jobs=g.runtime(project).card_jobs(
            {**binding,"card_path":path,"card_id":card["id"],"policy_digest":a.digest},
            card.get("lease") or {},offset,limit)
    return {"binding":binding,"card":card,"readiness":ready,"last_command_id":last,
            "runtime_jobs":jobs}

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
    def aidford_card(project:str,path:str,operation:str="get",chat_id:str|None=None,version:str|None=None,action:str|None=None,data:dict|None=None,command_id:str|None=None,offset:int=0,limit:int=20)->dict:
        """Read or resume a canonical card, reconcile a Core receipt, or transition the card. Resume is read-only and includes Core readiness and local job observations; offset/limit page local jobs. Mutations require a host-bound identity, current version, command ID and FSM lease. chat_id is an optional identity assertion, never a grant."""
        a=g.authority
        if operation=="get":return a.card(project,path)
        if operation=="resume":return resume_card(g,project,path,offset,limit)
        if operation=="receipt":
            if not command_id:raise ValueError("command ID required")
            return a.receipt(project,path,command_id)
        if operation=="command":
            if not version or not command_id or not action:raise ValueError("version/action/command_id required")
            return a.command(project,path,version,action,data or {},actor(g,project,chat_id),command_id)
        raise ValueError("unknown card operation")
    @mcp.tool()
    def aidford_plan_card(project:str,operation:str,command_id:str,path:str|None=None,version:str|None=None,action:str|None=None,data:dict|None=None)->dict:
        """Create or edit draft task material using the separately authorized project planner. Never approves, executes, accepts, archives or deletes tasks. Use exact current version for edits."""
        if not g.trusted:raise PermissionError("trusted runtime required")
        return g.authority.planning_call(project,operation,command_id,path,version,action,data)
    @mcp.tool()
    def aidford_run_task(project:str,path:str,version:str,job_id:str,command:str,shell:str="powershell",timeout:int=600,parallel:bool=False,chat_id:str|None=None)->dict:
        """Execute an owner-authorized job explicitly bound to the canonical card and live executor lease."""
        return bound_run(g,project,path,version,chat_id,job_id,[command],shell,timeout,parallel)
    @mcp.tool()
    def aidford_report_task(project:str,path:str,version:str,job_ids:list[str],command_id:str,submit:bool=False,chat_id:str|None=None,summary:str|None=None,next_steps:list[str]|None=None,references:list[str]|None=None)->dict:
        """Record observed terminal jobs and optional concise recovery material in one canonical card transition. Summary, next steps and references are model-reported, not independently verified. Never include secrets or raw logs. Retry the same command ID and exact report after response loss. Submit requires successful exit codes and independent acceptance."""
        return job_evidence(g,project,path,version,chat_id,job_ids,command_id,submit,summary,next_steps,references)
