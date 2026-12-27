"""Durable candidate jobs. Persist admission, fence execution, reconcile receipts."""
from __future__ import annotations
import threading, time, json
from .state import StateConflict

class CandidateJobs:
    TERMINAL = {"done", "failed", "unknown"}

    def __init__(self,w,actor):
        self.w=w; self.actor=actor
        self._lock=threading.Lock()
        self._threads={}
        with w.state.tx() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS candidate_jobs(
            id TEXT PRIMARY KEY, task TEXT NOT NULL, actor TEXT NOT NULL, fence INTEGER NOT NULL,
            status TEXT NOT NULL, result TEXT, updated REAL NOT NULL)""")

    @staticmethod
    def _finish(c,row,status,result):
        # Recovery and worker completion can race. A terminal receipt is immutable.
        c.execute("UPDATE candidate_jobs SET status=?,result=?,updated=? WHERE id=? AND status=?",
                  (status,json.dumps(result,ensure_ascii=False),time.time(),row["id"],row["status"]))

    def _reconcile(self,c,row):
        if row["status"] in self.TERMINAL:return row
        task=c.execute("SELECT * FROM tasks WHERE id=?",(row["task"],)).fetchone()
        same=bool(task and task["fence"]==row["fence"] and task["holder"]==row["actor"])
        if same and task["status"] in {"review","accepted"} and task["candidate"] and task["evidence"]:
            self._finish(c,row,"done",{"candidate":task["candidate"],"status":task["status"],
                                      "evidence":json.loads(task["evidence"])})
        elif not same or task["status"]!="running" or task["expires"] is None or task["expires"]<=time.time():
            # Queued means the effect never started. Running may have changed Git.
            # Never claim a failed execution or replay it without evidence.
            status="unknown" if row["status"]=="running" else "failed"
            self._finish(c,row,status,{"error":"lease lost; reconcile candidate before reclaiming",
                                      "code":"interrupted" if status=="unknown" else "lease_lost"})
        return c.execute("SELECT * FROM candidate_jobs WHERE id=?",(row["id"],)).fetchone()

    def status(self,id):
        with self.w.state.tx() as c:
            row=c.execute("SELECT * FROM candidate_jobs WHERE id=? AND actor=?",(id,self.actor)).fetchone()
            if row is None:raise KeyError("unknown candidate job")
            r=dict(self._reconcile(c,row))
            if r["result"]:r["result"]=json.loads(r["result"])
            return r

    def start(self,task,fence):
        id=f"{task}-{fence}"
        with self._lock:
            with self.w.state.tx() as c:
                existing=c.execute("SELECT * FROM candidate_jobs WHERE id=?",(id,)).fetchone()
                if existing:
                    if existing["actor"]!=self.actor:raise StateConflict("job belongs to another session")
                    if existing["task"]!=task or existing["fence"]!=fence:raise StateConflict("job identity mismatch")
                    row=self._reconcile(c,existing)
                    if row["status"]!="queued":return {"id":id,"status":row["status"]}
                else:
                    self.w.state.lease(c,task,self.actor,fence)
                    c.execute("INSERT INTO candidate_jobs VALUES(?,?,?,?,?,?,?)",(id,task,self.actor,fence,"queued",None,time.time()))
            # Drop finished thread references; SQLite is the authoritative queue.
            self._threads={key:t for key,t in self._threads.items() if t.is_alive()}
            if id not in self._threads:
                thread=threading.Thread(target=self._run,args=(id,task,fence),daemon=True,name=f"aidford-{id}")
                self._threads[id]=thread
                thread.start()
        return {"id":id,"status":self.status(id)["status"]}

    def _run(self,id,task,fence):
        # Claim before any external effect. A losing contender MUST NOT write
        # a failure receipt for another worker, even if the lease has expired.
        with self.w.state.tx() as c:
            row=c.execute("SELECT * FROM candidate_jobs WHERE id=? AND actor=?",(id,self.actor)).fetchone()
            if row is None or row["status"]!="queued":return
            row=self._reconcile(c,row)
            if row["status"]!="queued":return
            self.w.state.lease(c,task,self.actor,fence)
            changed=c.execute("UPDATE candidate_jobs SET status='running',updated=? WHERE id=? AND status='queued'",(time.time(),id)).rowcount
            if not changed:return
        try:
            result=self.w.submit(task,self.actor,fence)
            status="done"
        except Exception as e:
            result={"error":str(e)[:1000]}
            status="failed"
        with self.w.state.tx() as c:
            row=c.execute("SELECT * FROM candidate_jobs WHERE id=? AND actor=?",(id,self.actor)).fetchone()
            if row is None or row["status"]!="running":return
            if status=="failed":
                # A lost response after the authoritative candidate commit is
                # not a failed job. Recover the committed evidence first.
                task_row=c.execute("SELECT * FROM tasks WHERE id=?",(task,)).fetchone()
                if task_row and task_row["fence"]==fence and task_row["holder"]==self.actor and task_row["status"] in {"review","accepted"}:
                    self._reconcile(c,row)
                    return
            self._finish(c,row,status,result)

    def recover(self):
        # Reconcile receipts on restart or polling. Never re-launch running work.
        with self.w.state.tx() as c:
            rows=c.execute("SELECT * FROM candidate_jobs WHERE actor=? AND status IN ('queued','running')",(self.actor,)).fetchall()
            pending=[dict(r) for r in (self._reconcile(c,row) for row in rows) if r["status"]=="queued"]
        for r in pending:
            try:self.start(r["task"],r["fence"])
            except StateConflict:pass
