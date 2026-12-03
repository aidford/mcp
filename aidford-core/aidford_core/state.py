from __future__ import annotations
import sqlite3, json, time, secrets
from contextlib import contextmanager
from pathlib import Path
from .contracts import TaskContract, SessionContract, Model

class StateConflict(RuntimeError): pass

class State:
    """Durable queue, monotonic leases, immutable contracts and append-only event log."""
    def __init__(self, path):
        self.path=Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.tx() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, contract TEXT NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL, fence INTEGER NOT NULL DEFAULT 0, holder TEXT, expires REAL, attempts INTEGER NOT NULL DEFAULT 0, candidate TEXT, evidence TEXT);
            CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, body TEXT NOT NULL, heartbeat REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS models(id TEXT PRIMARY KEY, body TEXT NOT NULL, available_after REAL NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, kind TEXT NOT NULL, task TEXT, actor TEXT, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS checkpoints(task TEXT NOT NULL, fence INTEGER NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL, body TEXT NOT NULL, PRIMARY KEY(task,fence));
            CREATE TABLE IF NOT EXISTS integrations(task TEXT PRIMARY KEY, sha TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS controls(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS model_outcomes(seq INTEGER PRIMARY KEY,model TEXT NOT NULL,kind TEXT NOT NULL,seconds REAL NOT NULL,at REAL NOT NULL);
            """)
    @contextmanager
    def tx(self):
        c=sqlite3.connect(self.path,timeout=20,isolation_level=None)
        c.row_factory=sqlite3.Row
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except BaseException:
            c.rollback(); raise
        finally: c.close()
    @staticmethod
    def event(c,kind,task=None,actor=None,body=None):
        c.execute("INSERT INTO events(at,kind,task,actor,body) VALUES(?,?,?,?,?)",(time.time(),kind,task,actor,json.dumps(body or {},ensure_ascii=False)))
    def submit(self, contract: TaskContract, actor: str):
        with self.tx() as c:
            row=c.execute("SELECT digest FROM tasks WHERE id=?",(contract.id,)).fetchone()
            if row:
                if row["digest"]!=contract.digest(): raise StateConflict("contract immutable; use new task id")
                return contract.id
            for dep in contract.dependencies:
                if dep==contract.id or not c.execute("SELECT 1 FROM tasks WHERE id=?",(dep,)).fetchone():
                    raise StateConflict("dependency must already exist")
            c.execute("INSERT INTO tasks(id,contract,digest,status) VALUES(?,?,?,?)",(contract.id,contract.model_dump_json(),contract.digest(),"queued"))
            self.event(c,"submitted",contract.id,actor,{"digest":contract.digest()})
            return contract.id
    def register(self, session: SessionContract):
        with self.tx() as c:
            existing=c.execute("SELECT body FROM sessions WHERE id=?",(session.id,)).fetchone()
            if existing and existing["body"]!=session.model_dump_json(): raise StateConflict("session identity immutable")
            c.execute("INSERT INTO sessions VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET heartbeat=excluded.heartbeat",(session.id,session.model_dump_json(),time.time()))
            self.event(c,"session",actor=session.id,body={"provider":session.provider})
    def get(self,id):
        with self.tx() as c:
            row=c.execute("SELECT * FROM tasks WHERE id=?",(id,)).fetchone()
            if not row: raise KeyError(id)
            return dict(row)
    def list(self):
        with self.tx() as c: return [dict(r) for r in c.execute("SELECT * FROM tasks ORDER BY rowid")]
    def sessions(self):
        with self.tx() as c: return [{"session":json.loads(r["body"]),"heartbeat":r["heartbeat"]} for r in c.execute("SELECT * FROM sessions ORDER BY heartbeat DESC")]
    def events(self,since=0):
        with self.tx() as c: return [dict(r) for r in c.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT 100",(since,))]
    def claim(self,id,actor,ttl=120):
        if not 1<=ttl<=3600: raise ValueError("lease duration")
        with self.tx() as c:
            row=c.execute("SELECT * FROM tasks WHERE id=?",(id,)).fetchone()
            if not row: raise KeyError(id)
            contract=TaskContract.model_validate_json(row["contract"])
            session=c.execute("SELECT body FROM sessions WHERE id=?",(actor,)).fetchone()
            if not session: raise StateConflict("unknown session")
            s=SessionContract.model_validate_json(session["body"])
            if s.role!="worker" or s.project!=contract.project: raise StateConflict("not project worker")
            if row["status"]!="queued" and not(row["status"]=="running" and row["expires"]<time.time()):
                raise StateConflict("task unavailable")
            if row["attempts"]>=contract.max_attempts: raise StateConflict("attempt budget exhausted")
            for dep in contract.dependencies:
                if c.execute("SELECT status FROM tasks WHERE id=?",(dep,)).fetchone()[0]!="accepted": raise StateConflict("dependency not accepted")
            fence=row["fence"]+1
            c.execute("UPDATE tasks SET status='running',holder=?,expires=?,fence=?,attempts=attempts+1 WHERE id=?",(actor,time.time()+ttl,fence,id))
            self.event(c,"claimed",id,actor,{"fence":fence})
            return fence
    @staticmethod
    def lease(c,id,actor,fence):
        row=c.execute("SELECT * FROM tasks WHERE id=?",(id,)).fetchone()
        if not row or row["status"]!="running" or row["holder"]!=actor or row["fence"]!=fence or row["expires"]<time.time():
            raise StateConflict("stale lease")
        return row
    def heartbeat(self,id,actor,fence,ttl=120):
        if not 1<=ttl<=3600: raise ValueError("lease duration")
        with self.tx() as c:
            self.lease(c,id,actor,fence)
            c.execute("UPDATE tasks SET expires=? WHERE id=?",(time.time()+ttl,id))
            c.execute("UPDATE sessions SET heartbeat=? WHERE id=?",(time.time(),actor))
    def fail(self,id,actor,fence,kind,detail=""):
        if kind not in {"quota","network","timeout","quality","cancelled"}: raise ValueError("failure kind")
        with self.tx() as c:
            row=self.lease(c,id,actor,fence)
            contract=TaskContract.model_validate_json(row["contract"])
            refund=kind in {"quota","network","cancelled"}
            status="queued" if refund or row["attempts"]<contract.max_attempts else "blocked"
            c.execute("UPDATE tasks SET status=?,holder=NULL,expires=NULL,attempts=attempts-? WHERE id=?",(status,int(refund),id))
            self.event(c,"failed",id,actor,{"kind":kind,"detail":detail[:2000]})
    def candidate(self,id,actor,fence,sha,evidence):
        with self.tx() as c:
            self.lease(c,id,actor,fence)
            if not all(evidence.get(k) is True for k in ("V0","V1","V2")): raise StateConflict("gates incomplete")
            c.execute("UPDATE tasks SET status='review',candidate=?,evidence=?,expires=NULL WHERE id=?",(sha,json.dumps(evidence),id))
            self.event(c,"candidate",id,actor,{"sha":sha})
    def review(self,id,actor,sha,approved,reason):
        with self.tx() as c:
            row=c.execute("SELECT * FROM tasks WHERE id=?",(id,)).fetchone()
            s=c.execute("SELECT body FROM sessions WHERE id=?",(actor,)).fetchone()
            if not row or row["status"]!="review" or row["candidate"]!=sha or actor==row["holder"] or not s: raise StateConflict("invalid review")
            session=SessionContract.model_validate_json(s["body"])
            if session.role not in {"reviewer","owner"} or session.project!=TaskContract.model_validate_json(row["contract"]).project or not reason.strip(): raise StateConflict("independent project review required")
            contract=TaskContract.model_validate_json(row["contract"])
            status="accepted" if approved else ("queued" if row["attempts"]<contract.max_attempts else "blocked")
            evidence=json.loads(row["evidence"]); evidence["V3"]=approved; evidence["reviewer"]=actor; evidence["reason"]=reason
            c.execute("UPDATE tasks SET status=?,evidence=? WHERE id=?",(status,json.dumps(evidence),id))
            self.event(c,"review",id,actor,{"approved":approved,"sha":sha})
    def put_model(self, model: Model):
        with self.tx() as c:
            c.execute("INSERT INTO models(id,body) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",(model.id,model.model_dump_json()))
    def cooldown(self,id,seconds):
        with self.tx() as c: c.execute("UPDATE models SET available_after=MAX(available_after,?) WHERE id=?",(time.time()+max(1,seconds),id))
    def models(self):
        with self.tx() as c: return [dict(r) for r in c.execute("SELECT * FROM models")]
    def route(self,policy,minimum=1024,solo=None):
        eligible=[]
        for row in self.models():
            m=Model.model_validate_json(row["body"])
            if not m.enabled or row["available_after"]>time.time() or m.context_window<minimum or (solo and m.id!=solo): continue
            if policy=="local_only" and not m.local: continue
            if policy in {"strict_free","local_only"} and not (m.local or m.verified_free): continue
            eligible.append(m)
        stats={}
        for r in self.outcomes():
            stats.setdefault(r["model"],{})[r["kind"]]=r["count"]
        def score(m):
            h=stats.get(m.id,{})
            good=h.get("candidate",0); bad=h.get("quality",0)
            # Bayesian shrinkage toward configured prior; infrastructure failures do not reduce quality.
            return (2*m.quality+good)/(2+good+bad)
        return sorted(eligible,key=lambda m:(-score(m),m.id))

    def checkpoint(self,id,actor,fence,summary,artifacts=()):
        if not summary.strip() or len(summary)>4000 or len(artifacts)>20 or any(len(x)>300 for x in artifacts):
            raise ValueError("checkpoint must be compact")
        body={"summary":summary,"artifacts":list(artifacts)}
        with self.tx() as c:
            self.lease(c,id,actor,fence)
            c.execute("INSERT INTO checkpoints VALUES(?,?,?,?,?) ON CONFLICT(task,fence) DO UPDATE SET at=excluded.at,body=excluded.body",(id,fence,actor,time.time(),json.dumps(body,ensure_ascii=False)))
            self.event(c,"checkpoint",id,actor,{"fence":fence})
        return body

    def last_checkpoint(self,id):
        with self.tx() as c:
            r=c.execute("SELECT * FROM checkpoints WHERE task=? ORDER BY fence DESC LIMIT 1",(id,)).fetchone()
            return None if r is None else {**dict(r),"body":json.loads(r["body"])}

    def recover_expired(self):
        result=[]
        with self.tx() as c:
            for row in c.execute("SELECT * FROM tasks WHERE status='running' AND expires<?",(time.time(),)).fetchall():
                task=TaskContract.model_validate_json(row["contract"])
                # A lost worker is infrastructure failure, not a quality failure.
                c.execute("UPDATE tasks SET status='queued',holder=NULL,expires=NULL,attempts=MAX(0,attempts-1) WHERE id=?",(row["id"],))
                self.event(c,"lease_expired",row["id"],row["holder"],{"fence":row["fence"]})
                result.append(row["id"])
        return result

    def paused(self):
        with self.tx() as c:
            r=c.execute("SELECT value FROM controls WHERE key='paused'").fetchone()
            return bool(r and r[0]=="1")

    def set_paused(self,paused):
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO controls VALUES('paused',?)",("1" if paused else "0",))
            self.event(c,"dispatch_paused" if paused else "dispatch_resumed",actor="owner")

    def mark_integrated(self,id,sha):
        with self.tx() as c:
            r=c.execute("SELECT status,candidate FROM tasks WHERE id=?",(id,)).fetchone()
            if not r or r["status"]!="accepted" or r["candidate"]!=sha: raise StateConflict("not independently accepted")
            prev=c.execute("SELECT sha FROM integrations WHERE task=?",(id,)).fetchone()
            if prev:
                if prev[0]!=sha: raise StateConflict("integration changed")
                return
            c.execute("INSERT INTO integrations VALUES(?,?,?)",(id,sha,time.time()))
            self.event(c,"integrated",id,"owner",{"sha":sha})

    def dispatchable(self,head):
        with self.tx() as c:
            accepted={r[0] for r in c.execute("SELECT task FROM integrations")}
            result=[]
            for r in c.execute("SELECT * FROM tasks WHERE status='queued' ORDER BY rowid"):
                t=TaskContract.model_validate_json(r["contract"])
                if t.base_sha==head and set(t.dependencies)<=accepted and r["attempts"]<t.max_attempts:
                    result.append(t.id)
            return result

    def record_outcome(self,model,kind,seconds):
        if kind not in {"candidate","quota","network","timeout","quality"}: raise ValueError("unknown outcome")
        with self.tx() as c:
            c.execute("INSERT INTO model_outcomes(model,kind,seconds,at) VALUES(?,?,?,?)",(model,kind,max(0,seconds),time.time()))

    def outcomes(self):
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT model,kind,COUNT(*) AS count,AVG(seconds) AS mean_seconds FROM model_outcomes GROUP BY model,kind")]
