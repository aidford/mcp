"""Durable, bounded candidate job queue for MCP calls with short transport deadlines."""
from __future__ import annotations
import threading, time, json
from .state import StateConflict

class CandidateJobs:
    def __init__(self,w,actor):
        self.w=w; self.actor=actor
        self._lock=threading.Lock()
        self._threads={}
        with w.state.tx() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS candidate_jobs(
            id TEXT PRIMARY KEY, task TEXT NOT NULL, actor TEXT NOT NULL, fence INTEGER NOT NULL,
            status TEXT NOT NULL, result TEXT, updated REAL NOT NULL)""")

    def status(self,id):
        with self.w.state.tx() as c:
            r=c.execute("SELECT * FROM candidate_jobs WHERE id=? AND actor=?",(id,self.actor)).fetchone()
            if r is None:raise KeyError("unknown candidate job")
            r=dict(r)
            if r["result"]:r["result"]=json.loads(r["result"])
            return r

    def start(self,task,fence):
        id=f"{task}-{fence}"
        with self._lock:
            with self.w.state.tx() as c:
                existing=c.execute("SELECT * FROM candidate_jobs WHERE id=?",(id,)).fetchone()
                if existing and existing["actor"]!=self.actor:raise StateConflict("job belongs to another session")
                if existing and existing["status"] in {"done","failed"}:
                    return {"id":id,"status":existing["status"]}
                self.w.state.lease(c,task,self.actor,fence)
                # A lost process cannot leave a lease renewed indefinitely.
                # Persist queued work before starting the local worker.
                if not existing:
                    c.execute("INSERT INTO candidate_jobs VALUES(?,?,?,?,?,?,?)",(id,task,self.actor,fence,"queued",None,time.time()))
            if id not in self._threads or not self._threads[id].is_alive():
                thread=threading.Thread(target=self._run,args=(id,task,fence),daemon=True,name=f"aidford-{id}")
                self._threads[id]=thread
                thread.start()
        return {"id":id,"status":self.status(id)["status"]}

    def _run(self,id,task,fence):
        try:
            with self.w.state.tx() as c:
                self.w.state.lease(c,task,self.actor,fence)
                # One job claim at a time, even with parallel MCP connections.
                changed=c.execute("UPDATE candidate_jobs SET status='running',updated=? WHERE id=? AND status='queued'",(time.time(),id)).rowcount
                if not changed:return
            result=self.w.submit(task,self.actor,fence)
            status="done"
        except Exception as e:
            result={"error":str(e)[:1000]}
            status="failed"
        with self.w.state.tx() as c:
            c.execute("UPDATE candidate_jobs SET status=?,result=?,updated=? WHERE id=?",(status,json.dumps(result,ensure_ascii=False),time.time(),id))

    def recover(self):
        # Only tasks still holding the same valid lease can be resumed.
        # Running jobs are not retried blindly: after an interruption the owner
        # can recover the exact candidate or reclaim with a fresh fenced worktree.
        with self.w.state.tx() as c:
            rows=c.execute("SELECT * FROM candidate_jobs WHERE actor=? AND status IN ('queued','running')",(self.actor,)).fetchall()
            for r in rows:
                t=c.execute("SELECT * FROM tasks WHERE id=?",(r["task"],)).fetchone()
                if t and t["status"] in {"review","accepted"} and t["fence"]==r["fence"] and t["holder"]==self.actor:
                    result={"candidate":t["candidate"],"status":t["status"],"evidence":json.loads(t["evidence"])}
                    c.execute("UPDATE candidate_jobs SET status='done',result=?,updated=? WHERE id=?",(json.dumps(result),time.time(),r["id"]))
                elif not t or t["status"]!="running" or t["fence"]!=r["fence"] or t["holder"]!=self.actor or t["expires"]<time.time():
                    c.execute("UPDATE candidate_jobs SET status='failed',result=?,updated=? WHERE id=?",(json.dumps({"error":"lease lost; reclaim with a new fence"}),time.time(),r["id"]))
        # A queued job is safe to start again on a new process.
        with self.w.state.tx() as c:
            pending=[dict(r) for r in c.execute("SELECT * FROM candidate_jobs WHERE actor=? AND status='queued'",(self.actor,))]
        for r in pending:
            try:self.start(r["task"],r["fence"])
            except StateConflict:pass
