from pathlib import Path
import re
def patch(root):
 p=root/'gateway.py';s=p.read_text(encoding='utf8')
 if 'from .canonical import from_gateway' not in s:
  needle='                self.workspaces[name]=Workspace(entry["repo"],name,entry["data"])'
  assert needle in s
  s=s.replace(needle,needle+'\n        from .canonical import from_gateway\n        self.authority=from_gateway(self,registry)',1)
  # Both source and locally routed build variants supported.
  if 'def cards(self, project, offset=0, limit=100):' in s:
   s=s.replace('cards = workspace.memory.tasks(workspace.project)','cards = self.authority.tasks(workspace.project) if self.authority else workspace.memory.tasks(workspace.project)',1)
  else:
   needle='    def context(self,project=None,query="",budget=16000):'
   assert needle in s
   s=s.replace(needle,'''    def cards(self,project,offset=0,limit=100):
        if offset<0 or not 1<=limit<=500:raise ValueError("invalid page")
        w=self.workspace(project);cards=self.authority.tasks(w.project) if self.authority else w.memory.tasks(w.project)
        counts={}
        for c in cards:
            status=str(c["properties"].get("status") or "(unset)");counts[status]=counts.get(status,0)+1
        return {"project":w.project,"total_cards":len(cards),"status_counts":counts,"cards":cards[offset:offset+limit],"next_offset":min(len(cards),offset+limit)}
'''+needle,1)
  s=s.replace('        if self.trusted: out["jobs"]','        if self.authority:out["memory_binding"]=self.authority.binding(w.project)\n        if self.trusted: out["jobs"]',1)
  s=s.replace('("memory",w.memory.brief(w.project))','("memory",self.authority.brief(w.project) if self.authority else w.memory.brief(w.project))')
  s=s.replace('("cards",w.memory.tasks(w.project))','("cards",self.cards(w.project,limit=500)["cards"])')
  s=s.replace('[r for r in w.memory.search(query,20) if r["path"].startswith(f"???????/{w.project}/")]','self.authority.search(w.project,query,20) if self.authority else [r for r in w.memory.search(query,20) if r["path"].startswith(f"???????/{w.project}/")]')
  s=s.replace('        cards=w.memory.tasks(w.project)','        cards=self.authority.tasks(w.project) if self.authority else w.memory.tasks(w.project)')
  # Bound job identity is included in the persisted spec/digest atomically before dispatch.
  s=re.sub(r'def start\(self,id,commands,shell,timeout,parallel=False(?:,actor=None)?\):','def start(self,id,commands,shell,timeout,parallel=False,actor=None,task_binding=None):',s,count=1)
  if 'spec["actor"] = actor' not in s:
   s=s.replace('        sha=digest(spec)','        if actor is not None:spec["actor"]=actor\n        sha=digest(spec)',1)
  s=s.replace('        sha=digest(spec)','        if task_binding is not None:spec["task_binding"]=task_binding\n        sha=digest(spec)',1)
  # Revoked/expired canonical lease: prevent starting subsequent steps and stop current process.
  # Match both installed and source worker implementations by existing shared lines.
  s=s.replace('    state="succeeded"; code=0; detail=""','''    state="succeeded"; code=0; detail=""
    task_binding=spec.get("task_binding")
    def lease_ok():
        if task_binding is None:return True
        try:
            from .canonical import validate_worker_binding
            validate_worker_binding(task_binding,spec["repo"]);return True
        except Exception:return False
''',1)
  s=s.replace('            for i,cmd in enumerate(spec["commands"],1):','''            for i,cmd in enumerate(spec["commands"],1):
                if not lease_ok():state="cancelled";code=None;detail="canonical lease unavailable";break''',1)
  s=s.replace('                while p.poll() is None:', '''                next_lease_check=time.monotonic()+3
                while p.poll() is None:
                    if task_binding is not None and time.monotonic()>=next_lease_check:
                        if not lease_ok():state="cancelled";detail="canonical lease unavailable";stop_tree(p);break
                        next_lease_check=time.monotonic()+3''',1)
  p.write_text(s,encoding='utf8')
 p=root/'cli.py';s=p.read_text(encoding='utf8')
 if 'register_canonical_tools' not in s:
  s=s.replace('    def scoped(path):','''    def legacy_memory_guard():
        if gateway.authority is not None:raise PermissionError("legacy local memory disabled; use aidford_memory or aidford_card with explicit project")
    def scoped(path):''',1)
  # Guard only the legacy memory/task functions, not source/contract tools.
  names={"memory_brief","memory_read","memory_search","memory_write","memory_changes","memory_handoff","memory_list","memory_graph","task_move","task_set","task_list","task_add","task_claim","task_release"}
  lines=s.splitlines(keepends=True)
  for i in reversed(range(len(lines))):
   m=re.match(r'    def (\w+)\(',lines[i])
   if not m or m.group(1) not in names:continue
   j=i+1
   if lines[j].lstrip().startswith('"""'):
    if lines[j].count('"""')==2:j+=1
    else:
     j+=1
     while '"""' not in lines[j]:j+=1
     j+=1
   lines.insert(j,'        legacy_memory_guard()\n')
  s=''.join(lines)
  needle='    gateway=Gateway(w,session,registry,trusted_runtime,external_runtime)'
  assert needle in s
  s=s.replace(needle,needle+'\n    from .canonical_tools import register as register_canonical_tools\n    register_canonical_tools(mcp,gateway)',1)
  if 'def aidford_cards(' not in s:
   needle='    @mcp.tool()\n    def aidford_read('
   s=s.replace(needle,'''    @mcp.tool()
    def aidford_cards(project:str,offset:int=0,limit:int=100)->dict:
        """List canonical project cards with explicit project identity."""
        return gateway.cards(project,offset,limit)
'''+needle,1)
  p.write_text(s,encoding='utf8')
if __name__=="__main__":
 import sys
 patch(Path(sys.argv[1]))
