"""ChatGPT in any chat as an executor of the Aidford factory (MCP-112).

The Code factory hands each step of a card to an executor as a task: natural text with the files and tests the step
needs, through the executor contract aidford.executor.v1 (EXECUTOR-CONTRACT.md in Aidford Code). Browser Handoff
serves that contract for a ChatGPT tab on the owner's computer. This station serves the same /v1 API to the factory on
the server, on a Unix socket only the factory's own system user may use. A factory job waits here until a ChatGPT
chat takes it with aidford_take_card and hands the answer back with aidford_submit_edits (cards.py).

The station keeps the tasks and answers of attempts the factory holds under a Core lease, and nothing else: Core keeps
the cards, and the factory alone turns an answer into a candidate, runs the tests and CI, merges and asks for
acceptance. A task no chat answers within JOB_TTL fails with the reason, so the factory blocks the card instead of
holding it forever. This module needs no Core.

CODE-194: the station also keeps the drafts chats ask the factory to test (aidford_try_edits). The factory reads the
waiting drafts (GET /v1/trials), runs a card's acceptance tests on one in a free tick and posts the result back
(POST /v1/trials/<id>); the chat reads it. The same draft of the same card is one trial. A draft the factory has not
run within TRIAL_TTL fails with why.

CODE-201: the station also keeps the files chats ask the factory to read (aidford_read_file), so a chat can change a
file the step's task does not show. The factory reads the waiting reads (GET /v1/reads), serves each from the card's
plan base in a free tick and posts the file back (POST /v1/reads/<id>); the chat reads it in parts. The same path of
the same attempt is one read. A read the factory has not served within READ_TTL fails with why.

CODE-208: a chat that took a task may end it with a report instead of an answer (aidford_report_plan): the card's
plan cannot be done as it stands, in the chat's words. The task fails with DISPUTED and those words; the factory
(aidford_code.chatgpt_executor reads that prefix) parks the card and its planner hands the words to the brain with
the next plan.
"""
from __future__ import annotations
import hashlib
import json
import os
import re
import socket
import socketserver
import sqlite3
import stat
import struct
import threading
import time
import uuid
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path

CONTRACT = "aidford.executor.v1"
ARTIFACT = "aidford.git-candidate.v1"
# The factory strips this line before it parses the answer (aidford_code.chatgpt_executor.PREFIXES).
PREFIX = "ChatGPT answer through Aidford MCP (not independently verified):\n"
CAPABILITIES = {"contract": CONTRACT, "idempotent_jobs": True, "cancellation": True, "handoff_mode": "mcp",
                "stations": True, "git_candidate": True, "verbatim_tasks": True, "send_once": False, "trials": True,
                "reads": True}
ENVELOPE = frozenset({"id", "title", "description", "criteria", "version", "space", "path", "lease_id", "job_id", "artifact"})
ACTIVE = ("queued", "running")
DISPUTED = "Plan disputed by the executor: "  # CODE-208: aidford_code.chatgpt_executor.DISPUTED reads this
PROBLEM_MIN, PROBLEM_CHARS = 40, 1500     # CODE-208: a report says what is wrong and where, in at most this much
ENDED = ("done", "cancelled", "failed")
PHASES = {"queued": "waiting_for_chat", "running": "taken", "done": "answered", "cancelled": "cancelled", "failed": "expired"}
JOB_TTL = 6 * 3600       # seconds a task may wait for a chat's answer
KEEP = 30 * 86400        # seconds an ended task stays readable
TASK_CHARS = 120_000     # the factory's task text (it refuses more than 90 kB itself)
ANSWER_BYTES = 100_000   # one answer, as Browser Handoff takes it
JOB_BYTES = 300_000      # one factory task
BODY_BYTES = 2_000_000   # one request: a file the factory serves for a read is the largest
STATIONS = 8
TRIAL_TTL = 30 * 60      # seconds a draft may wait for the factory to test it
TRIAL_KEEP = 86400       # seconds a tested draft's result stays readable
TRIALS = 8               # drafts waiting for the factory at a time
TRIAL_BATCH = 4          # drafts the factory reads at a time
RESULT_BYTES = 16_000
TRIAL_ID = re.compile(r"[0-9a-f]{32}")
READ_TTL = 10 * 60       # seconds a read may wait for the factory to serve it
READ_KEEP = 2 * 3600     # seconds a served file stays readable for the chat
READS = 16               # reads waiting for the factory at a time
READ_BATCH = 8           # reads the factory serves at a time
READ_BYTES = 1_500_000   # one served file as JSON (the factory serves files of at most 250 kB)
PATH_CHARS = 300


class Refused(ValueError):
    """A request the station does not carry out; the reason is safe to show."""


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def job_id(value):
    if not isinstance(value, str):
        raise Refused("Invalid job ID")
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise Refused("Invalid job ID") from None


def first_job(card_id, lease_id):
    """The factory's job ID for an attempt: card ID and lease ID (aidford_code.autopilot)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, str(card_id) + ":" + str(lease_id)))


def retry_job(ident):
    """The one retry of a rejected answer is its own job (aidford_code.chatgpt_executor.again)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, ident + ":again"))


class Station:
    """The factory's jobs for ChatGPT chats, in one SQLite file in the service's private state directory."""

    def __init__(self, path, clock=time.time, ttl=JOB_TTL):
        self.path = Path(path)
        self.clock = clock
        self.ttl = ttl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL,"
                      " card TEXT NOT NULL, state TEXT NOT NULL, evidence TEXT, error TEXT, by TEXT,"
                      " created REAL NOT NULL, updated REAL NOT NULL, taken REAL)")
            c.execute("CREATE INDEX IF NOT EXISTS jobs_card ON jobs(card, created)")
            c.execute("CREATE TABLE IF NOT EXISTS trials(id TEXT PRIMARY KEY, card TEXT NOT NULL, answer TEXT NOT NULL,"
                      " by TEXT, state TEXT NOT NULL, result TEXT, error TEXT, created REAL NOT NULL, updated REAL NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS reads(id TEXT PRIMARY KEY, card TEXT NOT NULL, path TEXT NOT NULL,"
                      " by TEXT, state TEXT NOT NULL, result TEXT, error TEXT, created REAL NOT NULL, updated REAL NOT NULL)")
        for p in (self.path, Path(str(self.path) + "-wal"), Path(str(self.path) + "-shm")):
            try:
                if p.exists():
                    p.chmod(0o600)
            except OSError:
                pass

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as c:
            c.row_factory = sqlite3.Row
            with c:
                yield c

    def _expire(self, c):
        """A task no chat answered within the TTL fails with why; the factory blocks the card with that reason."""
        hours = round(self.ttl / 3600, 1)
        c.execute("UPDATE jobs SET state='failed', error=?, updated=? WHERE state IN ('queued','running') AND created<?",
                  ("No ChatGPT chat answered this task through Aidford MCP within %g hours" % hours, self.clock(), self.clock() - self.ttl))
        c.execute("DELETE FROM jobs WHERE state IN ('done','cancelled','failed') AND updated<?", (self.clock() - KEEP,))
        c.execute("UPDATE trials SET state='failed', error=?, updated=? WHERE state='queued' AND created<?",
                  ("The factory did not test this draft within %d minutes: its slot was busy, or it is paused or stopped"
                   % (TRIAL_TTL // 60), self.clock(), self.clock() - TRIAL_TTL))
        c.execute("DELETE FROM trials WHERE state<>'queued' AND updated<?", (self.clock() - TRIAL_KEEP,))
        c.execute("UPDATE reads SET state='failed', error=?, updated=? WHERE state='queued' AND created<?",
                  ("The factory did not serve this file within %d minutes: it is busy, paused or stopped" % (READ_TTL // 60),
                   self.clock(), self.clock() - READ_TTL))
        c.execute("DELETE FROM reads WHERE state<>'queued' AND updated<?", (self.clock() - READ_KEEP,))

    def _row(self, c, ident):
        r = c.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone()
        if r is None:
            raise KeyError(ident)
        return r

    @staticmethod
    def public(r):
        """The job as the factory reads it (Browser Handoff's shape): state, the answer once done, where it stands."""
        out = {"job_id": r["id"], "state": r["state"], "updated_at": r["updated"],
               "handoff": {"mode": "mcp", "phase": PHASES.get(r["state"]), "attention": None, "station": None, "by": r["by"]}}
        if r["state"] == "done":
            out["evidence"] = r["evidence"]
        if r["state"] == "failed" and r["error"]:
            out["error"] = r["error"]
        return out

    # The factory's side: the /v1 API of the executor contract.

    def create(self, p):
        if not isinstance(p, dict) or set(p) != ENVELOPE or p.get("artifact") != ARTIFACT:
            raise Refused("Invalid job envelope: this station takes factory tasks only")
        ident = job_id(p["job_id"])
        p = {**p, "job_id": ident}
        for k in ENVELOPE - {"criteria", "job_id"}:
            if not isinstance(p[k], str) or len(p[k]) > (TASK_CHARS if k == "description" else 64000) or not p[k].strip():
                raise Refused("Invalid " + k)
        if not isinstance(p["criteria"], list) or not 1 <= len(p["criteria"]) <= 100 or \
                not all(isinstance(x, str) and x.strip() and len(x) <= 8000 for x in p["criteria"]):
            raise Refused("Invalid criteria")
        if ident not in (first_job(p["id"], p["lease_id"]), retry_job(first_job(p["id"], p["lease_id"]))):
            raise Refused("Job ID does not belong to this card and lease")
        raw = canonical(p)
        if len(raw.encode()) > JOB_BYTES:
            raise Refused("Job exceeds size")
        digest = hashlib.sha256(raw.encode()).hexdigest()
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            old = c.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone()
            if old is not None:
                if old["digest"] != digest:
                    raise Refused("Job identity reused with different material")
                return self.public(old)
            now = self.clock()
            c.execute("INSERT INTO jobs(id, digest, payload, card, state, created, updated) VALUES(?,?,?,?,'queued',?,?)",
                      (ident, digest, raw, p["id"], now, now))
            return self.public(self._row(c, ident))

    def get(self, ident):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            return self.public(self._row(c, job_id(ident)))

    def cancel(self, ident):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            r = self._row(c, job_id(ident))
            if r["state"] in ACTIVE:
                c.execute("UPDATE jobs SET state='cancelled', updated=? WHERE id=?", (self.clock(), r["id"]))
            return self.public(self._row(c, r["id"]))

    def ready(self):
        """Always ready: a task waits here for a chat, never for a free tab. The factory sends this station only the
        cards a chat took (its routing), one at a time per account. Each waiting task is a place in the feed."""
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            rows = c.execute("SELECT * FROM jobs WHERE state IN ('queued','running') ORDER BY created LIMIT ?", (STATIONS,)).fetchall()
        places = []
        for n, r in enumerate(rows, 1):
            p = json.loads(r["payload"])
            places.append({"n": n, "state": "busy" if r["state"] == "running" else "needs_you", "job_id": r["id"],
                           "card": p["id"], "title": str(p["title"])[:120]})
        return {"ready": True, "reason": None, "mode": "mcp",
                "stations": places or [{"n": 1, "state": "free", "job_id": None, "card": None, "title": None}]}

    def handle(self, method, path, body=None):
        """One /v1 request as (status, JSON body). Refused is 422, an unknown job 404, as Browser Handoff answers."""
        try:
            if "?" in path or "#" in path:
                return 400, {"error": "Query refused"}
            if method == "GET" and path == "/v1/capabilities":
                return 200, {**CAPABILITIES, "executor_trials": getattr(self, "executor_grants", None) is not None}
            if method == "GET" and path == "/v1/ready":
                return 200, self.ready()
            if method == "GET" and path == "/v1/quota":
                return 200, {"windows": [], "estimated_percent": None, "extra_usage_disabled": None,
                             "reason": "No ChatGPT quota telemetry; a chat takes each task itself"}
            if method == "POST" and path == "/v1/jobs":
                return 200, self.create(body)
            external = getattr(self, "executor_grants", None)
            if external is not None:
                if method == "GET" and path == "/v1/executor-trials":
                    return 200, external.factory_waiting()
                ext = re.fullmatch(r"/v1/executor-trials/([0-9a-f]{32})", path)
                if ext and method == "POST":
                    try:
                        return 200, external.factory_tested(ext[1], body)
                    except (ValueError, PermissionError):
                        return 422, {"error": "External trial no longer authorized"}
            if method == "GET" and path == "/v1/trials":
                return 200, self.waiting_trials()
            m = re.fullmatch(r"/v1/trials/([^/]+)", path)
            if m and method == "POST":
                return 200, self.tested(m[1], body)
            if method == "GET" and path == "/v1/reads":
                return 200, self.waiting_reads()
            m = re.fullmatch(r"/v1/reads/([^/]+)", path)
            if m and method == "POST":
                r = self.served(m[1], body)  # no file back: the factory reads at most 1 MB per answer
                return 200, {"read_id": r["read_id"], "state": r["state"]}
            m = re.fullmatch(r"/v1/jobs/([^/]+)(/cancel|/send_once)?", path)
            if m and method == "GET" and not m[2]:
                return 200, self.get(m[1])
            if m and method == "POST" and m[2]:
                if not isinstance(body, dict) or body.get("job_id") != m[1]:
                    raise Refused("Job ID mismatch")
                if m[2] == "/cancel":
                    return 200, self.cancel(m[1])
                self.job(m[1])  # an unknown job is 404, as for any other request
                raise Refused("Nothing to send: a ChatGPT chat takes this task with aidford_take_card")
            return 404, {"error": "Not found"}
        except Refused as e:
            return 422, {"error": str(e)[:250]}
        except KeyError:
            return 404, {"error": "Job not found"}

    # The chat's side: the MCP tools (cards.py).

    def latest(self, card_id):
        """The card's newest task (its retry, or a later attempt's), or None."""
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            r = c.execute("SELECT * FROM jobs WHERE card=? ORDER BY created DESC, rowid DESC LIMIT 1", (str(card_id),)).fetchone()
        return self.view(r) if r is not None else None

    def others(self, card_id):
        """Tasks of other cards that still wait for a chat: the factory hands this station one card at a time."""
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            rows = c.execute("SELECT * FROM jobs WHERE card<>? AND state IN ('queued','running') ORDER BY created", (str(card_id),)).fetchall()
        return [self.view(r) for r in rows]

    @staticmethod
    def view(r):
        p = json.loads(r["payload"])
        attempt = "retry" if r["id"] == retry_job(first_job(p["id"], p["lease_id"])) else "first"
        return {"job_id": r["id"], "state": r["state"], "card": p["id"], "space": p["space"], "path": p["path"],
                "lease_id": p["lease_id"], "title": p["title"], "task": p["description"], "attempt": attempt,
                "error": r["error"], "by": r["by"], "created": r["created"], "updated": r["updated"]}

    def job(self, ident):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            return self.view(self._row(c, job_id(ident)))

    def take(self, ident, by):
        """A chat took the task: the factory's feed shows it is being answered."""
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            r = self._row(c, job_id(ident))
            if r["by"] == "executor:freebuff":
                raise Refused("Job is assigned to the external executor")
            if r["state"] == "queued":
                c.execute("UPDATE jobs SET state='running', by=?, taken=?, updated=? WHERE id=?", (by, self.clock(), self.clock(), r["id"]))
            return self.view(self._row(c, r["id"]))

    def submit(self, ident, answer, by):
        """The chat's answer ends the task; the factory reads it on its next look. Repeating the same answer is no
        error; another answer to an answered task is refused."""
        if not isinstance(answer, str) or not answer.strip():
            raise Refused("The answer is empty")
        if len(answer.encode("utf-8")) > ANSWER_BYTES:
            raise Refused("The answer is over %d kB: send only the edits, long files as SEARCH/REPLACE blocks" % (ANSWER_BYTES // 1000))
        evidence = PREFIX + answer
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            r = self._row(c, job_id(ident))
            if r["by"] == "executor:freebuff":
                raise Refused("Job is assigned to the external executor")
            if r["state"] == "done":
                if r["evidence"] != evidence:
                    raise Refused("This task already has an answer; the factory is checking it")
                return self.view(r)
            if r["state"] not in ACTIVE:
                raise Refused("This task has ended (" + r["state"] + "); take the card again for its current task")
            c.execute("UPDATE jobs SET state='done', evidence=?, by=?, updated=?, taken=COALESCE(taken, ?) WHERE id=?",
                      (evidence, by, self.clock(), self.clock(), r["id"]))
            return self.view(self._row(c, r["id"]))


    def dispute(self, ident, problem, by):
        """CODE-208: the chat that took the task ends it with why its plan cannot be done as it stands; the factory
        reads the task as failed with DISPUTED and those words. The same report again is no error."""
        text = " ".join(str(problem or "").split())
        if len(text) < PROBLEM_MIN:
            raise Refused("Say what in the plan is wrong and where (a test or file path and line, and what is there "
                          "instead): %d characters at least" % PROBLEM_MIN)
        error = DISPUTED + text[:PROBLEM_CHARS]
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            r = self._row(c, job_id(ident))
            if r["by"] == "executor:freebuff":
                raise Refused("Job is assigned to the external executor")
            if r["state"] == "failed" and r["error"] == error:
                return self.view(r)
            if r["state"] == "done":
                raise Refused("This task already has an answer; the factory is checking it")
            if r["state"] not in ACTIVE:
                raise Refused("This task has ended (" + r["state"] + "); take the card again for its current task")
            c.execute("UPDATE jobs SET state='failed', error=?, by=?, updated=?, taken=COALESCE(taken, ?) WHERE id=?",
                      (error, by, self.clock(), self.clock(), r["id"]))
            return self.view(self._row(c, r["id"]))

    # CODE-194: drafts a chat asks the factory to test (aidford_try_edits).

    @staticmethod
    def answer_ok(answer):
        if not isinstance(answer, str) or not answer.strip():
            raise Refused("The answer is empty")
        if len(answer.encode("utf-8")) > ANSWER_BYTES:
            raise Refused("The answer is over %d kB: send only the edits, long files as SEARCH/REPLACE blocks" % (ANSWER_BYTES // 1000))

    @staticmethod
    def trial_view(r):
        out = {"trial_id": r["id"], "state": r["state"], "card": r["card"], "created": r["created"], "updated": r["updated"]}
        if r["state"] == "done":
            out["result"] = json.loads(r["result"])
        if r["error"]:
            out["error"] = r["error"]
        return out

    def trial(self, card_id, answer, by):
        """Queue a draft for the factory to test. The same draft of the same card is one trial: asking again returns
        where it stands and never runs it twice; one that ran out of time, or was replaced, waits again. A newer draft
        replaces the card's draft still waiting."""
        self.answer_ok(answer)
        card_id = str(card_id)
        ident = hashlib.sha256((card_id + "\0" + answer).encode()).hexdigest()[:32]
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            old = c.execute("SELECT * FROM trials WHERE id=?", (ident,)).fetchone()
            if old is not None and old["state"] in ("queued", "done"):
                return self.trial_view(old)
            now = self.clock()
            c.execute("UPDATE trials SET state='replaced', updated=? WHERE card=? AND state='queued'", (now, card_id))
            n = c.execute("SELECT COUNT(*) FROM trials WHERE state='queued'").fetchone()[0]
            if n >= TRIALS:
                raise Refused("The factory has %d drafts to test already; ask again in a few minutes" % n)
            c.execute("INSERT OR REPLACE INTO trials(id, card, answer, by, state, result, error, created, updated)"
                      " VALUES(?,?,?,?,'queued',NULL,NULL,?,?)", (ident, card_id, answer, by, now, now))
            return self.trial_view(c.execute("SELECT * FROM trials WHERE id=?", (ident,)).fetchone())

    def trial_state(self, ident):
        if not isinstance(ident, str) or not TRIAL_ID.fullmatch(ident):
            raise Refused("Invalid trial ID")
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            r = c.execute("SELECT * FROM trials WHERE id=?", (ident,)).fetchone()
        if r is None:
            raise Refused("No such trial")
        return self.trial_view(r)

    def waiting_trials(self):
        """The factory's side: drafts waiting to be tested, oldest first."""
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            rows = c.execute("SELECT * FROM trials WHERE state='queued' ORDER BY created, rowid LIMIT ?", (TRIAL_BATCH,)).fetchall()
        return {"trials": [{"trial_id": r["id"], "card": r["card"], "answer": r["answer"], "created": r["created"]} for r in rows]}

    def tested(self, ident, body):
        """The factory's result for a waiting draft. The same result again is no error."""
        if not isinstance(ident, str) or not TRIAL_ID.fullmatch(ident) or not isinstance(body, dict) or body.get("trial_id") != ident:
            raise Refused("Trial ID mismatch")
        result = body.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("passed"), bool):
            raise Refused("Invalid trial result")
        raw = canonical(result)
        if len(raw.encode()) > RESULT_BYTES:
            raise Refused("Trial result exceeds size")
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            r = c.execute("SELECT * FROM trials WHERE id=?", (ident,)).fetchone()
            if r is None:
                raise Refused("No such trial")
            if r["state"] == "done" and r["result"] == raw:
                return self.trial_view(r)
            if r["state"] != "queued":
                raise Refused("This draft is not waiting to be tested (" + r["state"] + ")")
            c.execute("UPDATE trials SET state='done', result=?, updated=? WHERE id=?", (raw, self.clock(), ident))
            return self.trial_view(c.execute("SELECT * FROM trials WHERE id=?", (ident,)).fetchone())

    # CODE-201: files a chat asks the factory to read (aidford_read_file).

    @staticmethod
    def read_view(r):
        out = {"read_id": r["id"], "state": r["state"], "card": r["card"], "path": r["path"], "created": r["created"],
               "updated": r["updated"]}
        if r["state"] == "done":
            out["result"] = json.loads(r["result"])
        if r["error"]:
            out["error"] = r["error"]
        return out

    def read(self, card_id, path, by, attempt=""):
        """Queue a file (or folder) for the factory to serve at the card's plan base. The same path of the same attempt
        (its lease) is one read: asking again returns where it stands, and a served file is read in parts without
        asking the factory again. One that ran out of time waits again."""
        if not isinstance(path, str) or len(path) > PATH_CHARS or "\x00" in path:
            raise Refused("path: a path inside the repository of at most %d characters" % PATH_CHARS)
        card_id = str(card_id)
        ident = hashlib.sha256((card_id + "\0" + str(attempt) + "\0" + path).encode()).hexdigest()[:32]
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            old = c.execute("SELECT * FROM reads WHERE id=?", (ident,)).fetchone()
            if old is not None and old["state"] in ("queued", "done"):
                return self.read_view(old)
            n = c.execute("SELECT COUNT(*) FROM reads WHERE state='queued'").fetchone()[0]
            if n >= READS:
                raise Refused("The factory has %d files to serve already; ask again in a minute" % n)
            now = self.clock()
            c.execute("INSERT OR REPLACE INTO reads(id, card, path, by, state, result, error, created, updated)"
                      " VALUES(?,?,?,?,'queued',NULL,NULL,?,?)", (ident, card_id, path, by, now, now))
            return self.read_view(c.execute("SELECT * FROM reads WHERE id=?", (ident,)).fetchone())

    def read_state(self, ident):
        if not isinstance(ident, str) or not TRIAL_ID.fullmatch(ident):
            raise Refused("Invalid read ID")
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            r = c.execute("SELECT * FROM reads WHERE id=?", (ident,)).fetchone()
        if r is None:
            raise Refused("No such read")
        return self.read_view(r)

    def waiting_reads(self):
        """The factory's side: reads waiting to be served, oldest first."""
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            rows = c.execute("SELECT * FROM reads WHERE state='queued' ORDER BY created, rowid LIMIT ?", (READ_BATCH,)).fetchall()
        return {"reads": [{"read_id": r["id"], "card": r["card"], "path": r["path"], "created": r["created"]} for r in rows]}

    def served(self, ident, body):
        """The factory's answer to a waiting read: the file ({"text"}), the folder ({"entries"}) or why not
        ({"error"}). The same answer again is no error."""
        if not isinstance(ident, str) or not TRIAL_ID.fullmatch(ident) or not isinstance(body, dict) or body.get("read_id") != ident:
            raise Refused("Read ID mismatch")
        result = body.get("result")
        if not isinstance(result, dict) or not (isinstance(result.get("text"), str) or isinstance(result.get("entries"), list)
                                                or isinstance(result.get("error"), str)):
            raise Refused("Invalid read result")
        raw = canonical(result)
        if len(raw.encode()) > READ_BYTES:
            raise Refused("Read result exceeds size")
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c)
            r = c.execute("SELECT * FROM reads WHERE id=?", (ident,)).fetchone()
            if r is None:
                raise Refused("No such read")
            if r["state"] == "done" and r["result"] == raw:
                return self.read_view(r)
            if r["state"] != "queued":
                raise Refused("This read is not waiting (" + r["state"] + ")")
            c.execute("UPDATE reads SET state='done', result=?, updated=? WHERE id=?", (raw, self.clock(), ident))
            return self.read_view(c.execute("SELECT * FROM reads WHERE id=?", (ident,)).fetchone())


# The socket the factory talks to. Only the configured system users may connect (SO_PEERCRED); nothing else listens.

def peer_uid(sock):
    """The connecting process's user ID (Linux SO_PEERCRED)."""
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "AidfordStation"
    sys_version = ""

    def log_message(self, *args):
        pass

    def address_string(self):
        return "local"

    def reply(self, status, data):
        raw = canonical(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve(self, method, body=None):
        try:
            status, data = self.server.station.handle(method, self.path, body)
        except Exception:
            status, data = 500, {"error": "Station operation failed"}
        self.reply(status, data)

    def do_GET(self):
        self.serve("GET")

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= BODY_BYTES:
                return self.reply(413, {"error": "Invalid body size"})
            self.connection.settimeout(10)
            raw = self.rfile.read(n)
            if len(raw) != n:
                return self.reply(400, {"error": "Incomplete body"})
            body = json.loads(raw)
        except (OSError, ValueError):
            return self.reply(400, {"error": "Invalid request"})
        if not isinstance(body, dict):
            return self.reply(422, {"error": "Expected JSON object"})
        self.serve("POST", body)


if hasattr(socketserver, "UnixStreamServer"):
    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

        def __init__(self, path, station, peers):
            self.station = station
            self.peers = frozenset(peers)
            super().__init__(path, Handler)

        def verify_request(self, request, client_address):
            try:
                return peer_uid(request) in self.peers
            except OSError:
                return False
else:  # pragma: no cover - Windows has no Unix sockets for this; the station runs on the Core host
    Server = None


def socket_path(value):
    """An absolute socket path in a directory only this service may change."""
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value or ".." in value.split("/") or len(value.encode()) > 100:
        raise ValueError("AIDFORD_MCP_STATION_SOCKET must be an absolute path of at most 100 bytes")
    return Path(value)


def listen(path, station, peers):
    """Bind the station's socket and serve it in a daemon thread; returns the server (shutdown() ends it)."""
    if Server is None:
        raise RuntimeError("the station needs Unix sockets (Linux)")
    path = Path(path)
    parent = os.stat(path.parent)
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise PermissionError("the station socket's directory must belong to this service and be writable by it alone")
    try:
        if stat.S_ISSOCK(os.lstat(path).st_mode):
            path.unlink()  # left by a previous run of this service
    except FileNotFoundError:
        pass
    server = Server(str(path), station, peers)
    # Anyone may connect; only the configured users are served (verify_request).
    os.chmod(path, 0o666)
    threading.Thread(target=server.serve_forever, name="aidford-station", daemon=True).start()
    return server


def peers(names):
    """System user names (or numeric IDs) allowed to use the station, as user IDs."""
    import pwd
    out = set()
    for name in names:
        name = name.strip()
        if not name:
            continue
        out.add(int(name) if name.isdigit() else pwd.getpwnam(name).pw_uid)
    if not out:
        raise ValueError("AIDFORD_MCP_STATION_PEER names no user")
    return out
