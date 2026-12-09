"""Explicit canonical project/card tools for the owner MCP."""
import hashlib,json,time
from pathlib import Path
from .parity import signer
from .privacy import guard,strings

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

def lease_guard(a,project,path):
    """A comment changes the card version and breaks a running executor's lease: wait for its release."""
    lease=(a.card(project,path) or {}).get("lease") or {}
    if lease.get("expires",0)>time.time():
        raise PermissionError(f"card is leased by {lease.get('actor')} until {time.strftime('%H:%M UTC',time.gmtime(lease['expires']))}; comment after the lease ends")

def signed(g,action,data):
    """A card comment names the chat that wrote it: an owner key shares its Core actor with the Projects web.
    No time in the line, so a retry with the same command ID stays identical."""
    data=dict(data or {})
    if action=="comment" and isinstance(data.get("text"),str):
        data["text"]=data["text"].rstrip()+"\n\n_— "+signer(g)+"_"
    return data

def register(mcp,g,execution=True):
    """Canonical Core tools. execution=False (remote mode) leaves out the job tools: no shell exists there."""
    if g.authority is None:return
    @mcp.tool()
    def aidford_memory(project:str,operation:str,path:str|None=None,text:str|None=None,mode:str="append",version:str|None=None,query:str="",section:str|None=None,data_b64:str|None=None,include_data:bool=False,include_text:bool=False)->dict:
        """Read and write the owner's notes in the canonical Core. project is a name from aidford_projects for that
        project's notes (paths inside «Проекты/<project>/»), or "vault" for his notes outside projects, anywhere else in
        his vault (for example «Знания/…» or «Поток/…»): use "vault" to record what the owner asks you to remember
        there. "vault" takes read, search and write; list, brief and handoff need a project. Folders closed to AI
        (System, Ключница, Ключи) are refused. Operations: list, brief, search (query), read (path, optional section),
        write (path, text, mode create, replace or append; replace needs the version read), handoff (text). Use
        aidford_card for task changes. For original attachments: asset_search (query name/path), asset_read
        (path; metadata and SHA-256 by default, include_data=true for original base64 bytes or include_text=true for UTF-8 text), asset_write
        (path, data_b64, mode create or replace with version). Trusted sessions only; 256 KiB chat
        transfer limit. Use the file UI for larger originals. No extra permission is granted."""
        a=g.authority;binding=a.binding(project)
        if operation=="list":result=a.list(project)
        elif operation=="brief":result=a.brief(project)
        elif operation=="search":result=a.search(project,query)
        elif operation=="read":result=a.read(project,path,section)
        elif operation=="write":
            if not g.trusted:raise PermissionError("trusted worker only")
            result=a.write(project,path,text,mode,version,signer=signer(g))
        elif operation in ("asset_search","asset_read","asset_write"):
            if not g.trusted:raise PermissionError("trusted worker only")
            from . import file_access
            if operation=="asset_search":result=file_access.search(a,project,query)
            elif operation=="asset_read":result=file_access.read(a,project,path,include_data,include_text)
            else:result=file_access.write(a,project,path,data_b64,mode,version)
        elif operation=="handoff":
            if not g.trusted:raise PermissionError("trusted worker only")
            result=a.handoff(project,text,signer=signer(g))
        else:raise ValueError("unknown memory operation")
        return {"binding":binding,"result":result}
    @mcp.tool()
    def aidford_card(project:str,path:str,operation:str="get",chat_id:str|None=None,version:str|None=None,action:str|None=None,data:dict|None=None,command_id:str|None=None)->dict:
        """Read or transition the exact canonical Projects card. Mutations require the host-bound identity, current version and command ID. A bot executor also needs the FSM lease. The owner's own key takes every card action the owner takes in Projects (edit, comment, properties, move, start, answer, verify, reject, accept, pause, resume, retry, cancel, reopen, hand_over, take_back, trash, restore_trash, merges) and Core decides; do the owner's decisions only when the owner tells you to. It waits while another actor holds the card's lease, except pause and cancel. chat_id is an optional identity assertion, never a grant."""
        a=g.authority
        if operation=="get":return a.card(project,path)
        if operation=="command":
            if not version or not command_id or not action:raise ValueError("version/action/command_id required")
            guard(*strings(data or {}))
            who=actor(g,project,chat_id)
            return a.command(project,path,version,action,signed(g,action,data),who,command_id)
        raise ValueError("unknown card operation")
    @mcp.tool()
    def aidford_plan_card(project:str,operation:str,command_id:str,path:str|None=None,version:str|None=None,action:str|None=None,data:dict|None=None)->dict:
        """Create or edit task material using the separately authorized project planner. A planner key creates drafts in the initial column and edits only draft material; the owner's own key creates cards in any column and mode (data: title, description, mode, status) and takes any card action. Use exact current version for edits."""
        if not g.trusted:raise PermissionError("trusted runtime required")
        guard(*strings(data or {}))
        if operation=="command" and action=="comment":lease_guard(g.authority,project,path)
        if operation=="command":data=signed(g,action,data)
        return g.authority.planning_call(project,operation,command_id,path,version,action,data)
    if not execution:return
    @mcp.tool()
    def aidford_run_task(project:str,path:str,version:str,job_id:str,command:str,shell:str="powershell",timeout:int=600,parallel:bool=False,chat_id:str|None=None)->dict:
        """Execute an owner-authorized job explicitly bound to the canonical card and live executor lease."""
        return bound_run(g,project,path,version,chat_id,job_id,[command],shell,timeout,parallel)
    @mcp.tool()
    def aidford_report_task(project:str,path:str,version:str,job_ids:list[str],command_id:str,submit:bool=False,chat_id:str|None=None)->dict:
        """Record observed terminal job results on the same canonical card; submit requires successful exit codes and still needs independent acceptance."""
        return job_evidence(g,project,path,version,chat_id,job_ids,command_id,submit)
