"""Revocable single-job capabilities for manually operated external agents."""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from pathlib import PurePosixPath

from . import privacy
from .station import ACTIVE, PREFIX, canonical, job_id

MAX_TTL = 6 * 3600
MAX_PACKAGE = 300_000
MAX_TRIALS = 12
BY = "executor:freebuff"


def _digest(token):
    if not isinstance(token, str) or not token.startswith("af-executor-") or len(token) != 55:
        raise PermissionError("Invalid executor grant")
    return hashlib.sha256(token.encode()).hexdigest()


def _file_path(path):
    if (not isinstance(path, str) or not path or len(path) > 300 or
            any(c in path for c in ("\\", ":", "\x00")) or
            any(p in ("", ".", "..") for p in path.split("/")) or
            PurePosixPath(path).is_absolute()):
        raise ValueError("Expected a canonical repository file path")
    return path


class ExecutorGrants:
    """The trusted owner reviews the complete packet before assignment.
    live(job) verifies the canonical Core card, exact lease and external authorization.
    Each write checks the grant and job in the same SQLite transaction.
    """

    def __init__(self, station, *, live, clock=time.time):
        self.station, self.live, self.clock = station, live, clock
        with station.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS executor_grants(
                digest TEXT PRIMARY KEY, job TEXT NOT NULL, lease TEXT NOT NULL,
                card TEXT NOT NULL, executor TEXT NOT NULL, expires REAL NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0, packet TEXT NOT NULL, UNIQUE(job))""")
            c.execute("""CREATE TABLE IF NOT EXISTS executor_trials(
                id TEXT PRIMARY KEY, job TEXT NOT NULL, answer TEXT NOT NULL,
                state TEXT NOT NULL, result TEXT, created REAL NOT NULL)""")

    def _current(self, c, job):
        latest = c.execute("SELECT id FROM jobs WHERE card=? ORDER BY created DESC,rowid DESC LIMIT 1",
                           (job["card"],)).fetchone()
        if not latest or latest["id"] != job["job_id"]:
            raise PermissionError("Job is no longer current")
        try:
            live = self.live(job)
        except Exception:
            raise PermissionError("Executor authorization unavailable") from None
        if live is not True:
            raise PermissionError("Executor job is not authorized")

    def issue(self, ident, executor, task, files, *, ttl=3600):
        """Trusted local administration only; not an MCP tool."""
        ident = job_id(ident)
        if executor != "freebuff":
            raise ValueError("Unsupported executor")
        if type(ttl) is not int or not 1 <= ttl <= MAX_TTL:
            raise ValueError("Invalid grant lifetime")
        if not isinstance(task, str) or not task.strip() or not isinstance(files, dict):
            raise ValueError("A reviewed task and file map are required")
        privacy.guard(task)
        for path, content in files.items():
            _file_path(path)
            if not isinstance(content, str):
                raise ValueError("Reviewed files must be text")
            privacy.guard(path, content)
        raw = canonical({"task": task, "files": files})
        if len(raw.encode()) > MAX_PACKAGE:
            raise ValueError("Reviewed packet exceeds size limit")
        token = "af-executor-" + secrets.token_urlsafe(32)
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self.station._expire(c)
            job = self.station.view(self.station._row(c, ident))
            if job["state"] != "queued" or job["by"]:
                raise PermissionError("Job is not available for assignment")
            self._current(c, job)
            if c.execute("SELECT 1 FROM executor_grants WHERE job=?", (ident,)).fetchone():
                raise PermissionError("Job already assigned")
            c.execute("""INSERT INTO executor_grants
                (digest,job,lease,card,executor,expires,packet) VALUES(?,?,?,?,?,?,?)""",
                      (_digest(token), ident, job["lease_id"], job["card"], executor,
                       self.clock() + ttl, raw))
            now = self.station.clock()
            c.execute("UPDATE jobs SET state='running',by=?,taken=?,updated=? WHERE id=?",
                      (BY, now, now, ident))
        return token

    def revoke(self, ident):
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            ident = job_id(ident)
            changed = c.execute("UPDATE executor_grants SET revoked=1 WHERE job=? AND revoked=0",
                                (ident,)).rowcount
            if changed:
                c.execute("UPDATE jobs SET state='cancelled',updated=? WHERE id=? AND by=? AND state IN ('queued','running')",
                          (self.station.clock(), ident, BY))
                c.execute("UPDATE executor_trials SET state='cancelled' WHERE job=? AND state='queued'", (ident,))
            return bool(changed)

    def _checked_row(self, c, row, ident=None):
        if row is None or row["revoked"] or row["expires"] <= self.clock():
            raise PermissionError("Invalid executor grant")
        if ident is not None and ident != row["job"]:
            raise PermissionError("Job is outside executor grant")
        self.station._expire(c)
        try:
            job = self.station.view(self.station._row(c, row["job"]))
        except KeyError:
            raise PermissionError("Executor job is no longer available") from None
        if (job["state"] not in ACTIVE or job["lease_id"] != row["lease"] or
                job["card"] != row["card"] or job["by"] != BY):
            raise PermissionError("Executor job is no longer available")
        self._current(c, job)
        return row

    def _checked(self, c, token, ident=None):
        row = c.execute("SELECT * FROM executor_grants WHERE digest=?", (_digest(token),)).fetchone()
        return self._checked_row(c, row, ident)

    def scope(self, token, ident=None):
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._checked(c, token, ident)
            return {k: row[k] for k in ("job", "card", "lease", "executor", "expires")}

    def task(self, token):
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._checked(c, token)
            packet = json.loads(row["packet"])
            return {"job_id": row["job"], "task": packet["task"], "files": sorted(packet["files"])}

    def read(self, token, path):
        path = _file_path(path)
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._checked(c, token)
            files = json.loads(row["packet"])["files"]
            if path not in files:
                raise PermissionError("File is outside executor grant")
            return files[path]

    def _answer_id(self, row, answer):
        self.station.answer_ok(answer)
        if privacy.SECRET.search(answer) or "af-executor-" in answer:
            raise PermissionError("Draft contains possible credentials")
        return hashlib.sha256((row["job"] + "\0" + answer).encode()).hexdigest()[:32]

    @staticmethod
    def _trial_view(row):
        out = {"trial_id": row["id"], "status": row["state"]}
        if row["state"] == "done":
            out["passed"] = json.loads(row["result"])["passed"]
        return out

    def trial(self, token, answer):
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            grant = self._checked(c, token)
            ident = self._answer_id(grant, answer)
            old = c.execute("SELECT * FROM executor_trials WHERE id=?", (ident,)).fetchone()
            if old is not None:
                return self._trial_view(old)
            n = c.execute("SELECT COUNT(*) FROM executor_trials WHERE job=?", (grant["job"],)).fetchone()[0]
            if n >= MAX_TRIALS:
                raise PermissionError("Task draft limit reached")
            c.execute("UPDATE executor_trials SET state='cancelled' WHERE job=? AND state='queued'", (grant["job"],))
            c.execute("INSERT INTO executor_trials VALUES(?,?,?,'queued',NULL,?)",
                      (ident, grant["job"], answer, self.clock()))
            return {"trial_id": ident, "status": "queued"}

    def factory_waiting(self):
        """Only the trusted factory Unix socket calls this."""
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            trials = c.execute("SELECT * FROM executor_trials WHERE state='queued' ORDER BY created LIMIT 16").fetchall()
            out = []
            for t in trials:
                try:
                    grant = self._checked_row(c, c.execute("SELECT * FROM executor_grants WHERE job=?",
                                                          (t["job"],)).fetchone())
                except PermissionError:
                    continue
                out.append({"trial_id": t["id"], "card": grant["card"], "job_id": grant["job"],
                            "lease_id": grant["lease"], "allowed_files": sorted(json.loads(grant["packet"])["files"]),
                            "answer": t["answer"]})
            return {"trials": out[:4]}

    def factory_tested(self, ident, body):
        if not isinstance(body, dict) or body.get("trial_id") != ident:
            raise ValueError("Trial ID mismatch")
        result = body.get("result")
        if not isinstance(result, dict) or type(result.get("passed")) is not bool:
            raise ValueError("Invalid trial result")
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            t = c.execute("SELECT * FROM executor_trials WHERE id=?", (ident,)).fetchone()
            if t is None or t["state"] != "queued":
                raise ValueError("No waiting executor trial")
            self._checked_row(c, c.execute("SELECT * FROM executor_grants WHERE job=?", (t["job"],)).fetchone())
            c.execute("UPDATE executor_trials SET state='done',result=? WHERE id=?",
                      (canonical({"passed": result["passed"]}), ident))
        return {"trial_id": ident, "state": "done"}

    def submit(self, token, answer):
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            grant = self._checked(c, token)
            ident = self._answer_id(grant, answer)
            t = c.execute("SELECT * FROM executor_trials WHERE id=? AND job=?", (ident, grant["job"])).fetchone()
            if t is None or t["state"] != "done" or json.loads(t["result"])["passed"] is not True:
                raise PermissionError("Only an exactly matching passing draft can be submitted")
            c.execute("UPDATE jobs SET state='done',evidence=?,updated=? WHERE id=? AND by=? AND state='running'",
                      (PREFIX + answer, self.station.clock(), grant["job"], BY))
            return {"status": "submitted", "job_id": grant["job"]}
