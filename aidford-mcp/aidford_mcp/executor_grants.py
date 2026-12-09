"""Task-bound capability grants for external manual executors (MCP-117).

This is the authorization primitive, not an owner OAuth grant. A grant is
bound to one immutable station job and an explicitly reviewed file package.
It must never be accepted by the owner MCP endpoint.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from pathlib import PurePosixPath

from .station import ACTIVE, canonical, job_id

MAX_TTL = 6 * 3600
MAX_PACKAGE = 300_000


def _digest(token: str) -> str:
    if not isinstance(token, str) or not token.startswith("af-executor-") or len(token) != 55:
        raise PermissionError("Invalid executor grant")
    return hashlib.sha256(token.encode()).hexdigest()


def _file_path(path: str) -> str:
    if (not isinstance(path, str) or not path or len(path) > 300 or
            any(c in path for c in ("\\", ":", "\x00")) or
            any(p in ("", ".", "..") for p in path.split("/")) or
            PurePosixPath(path).is_absolute()):
        raise ValueError("Expected a canonical repository file path")
    return path


class ExecutorGrants:
    """Keep token digests and reviewed task packets in the private station DB.

    The trusted owner/factory side supplies the reviewed task and files.
    Callers may not choose another job or request files outside that packet.
    Every use checks expiration, revocation and the latest live station job.
    Core lease and factory-side identity checks are additional requirements
    for executing trials/submissions, not replaced by this store.
    """

    def __init__(self, station, clock=time.time):
        self.station = station
        self.clock = clock
        with station.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS executor_grants(
                digest TEXT PRIMARY KEY, job TEXT NOT NULL, lease TEXT NOT NULL,
                card TEXT NOT NULL, executor TEXT NOT NULL, expires REAL NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0, packet TEXT NOT NULL,
                UNIQUE(job))""")

    def issue(self, ident: str, executor: str, task: str, files: dict[str, str],
              *, ttl: int = 3600) -> str:
        """Trusted administration only; issue after reviewing the entire packet."""
        ident = job_id(ident)
        if executor != "freebuff":
            raise ValueError("Unsupported executor")
        if type(ttl) is not int or not 1 <= ttl <= MAX_TTL:
            raise ValueError("Invalid grant lifetime")
        if not isinstance(task, str) or not task.strip() or not isinstance(files, dict):
            raise ValueError("A reviewed task and file map are required")
        for path, content in files.items():
            _file_path(path)
            if not isinstance(content, str):
                raise ValueError("Reviewed files must be text")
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
            latest = c.execute(
                "SELECT id FROM jobs WHERE card=? ORDER BY created DESC,rowid DESC LIMIT 1",
                (job["card"],)).fetchone()
            if not latest or latest["id"] != ident:
                raise PermissionError("Job is no longer current")
            if c.execute("SELECT 1 FROM executor_grants WHERE job=?", (ident,)).fetchone():
                raise PermissionError("Job already assigned")
            c.execute("""INSERT INTO executor_grants
                (digest,job,lease,card,executor,expires,packet) VALUES(?,?,?,?,?,?,?)""",
                      (_digest(token), ident, job["lease_id"], job["card"], executor,
                       self.clock() + ttl, raw))
        return token

    def revoke(self, ident: str) -> bool:
        """Trusted administration only; revoke by job ID, never by raw token."""
        with self.station.db() as c:
            return bool(c.execute("UPDATE executor_grants SET revoked=1 WHERE job=? AND revoked=0",
                                  (job_id(ident),)).rowcount)

    def _checked(self, c, token: str, ident: str | None = None):
        row = c.execute("SELECT * FROM executor_grants WHERE digest=?", (_digest(token),)).fetchone()
        if row is None or row["revoked"] or row["expires"] <= self.clock():
            raise PermissionError("Invalid executor grant")
        if ident is not None and ident != row["job"]:
            raise PermissionError("Job is outside executor grant")
        self.station._expire(c)
        job = self.station.view(self.station._row(c, row["job"]))
        latest = c.execute(
            "SELECT id FROM jobs WHERE card=? ORDER BY created DESC,rowid DESC LIMIT 1",
            (row["card"],)).fetchone()
        if (not latest or latest["id"] != row["job"] or job["state"] not in ACTIVE or
                job["lease_id"] != row["lease"] or job["card"] != row["card"] or
                job["by"] not in (None, "", "executor:" + row["executor"])):
            raise PermissionError("Executor job is no longer available")
        return row

    def scope(self, token: str, ident: str | None = None) -> dict:
        """Return internal scope only; do not expose card/lease IDs to a client."""
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._checked(c, token, ident)
            return {k: row[k] for k in ("job", "card", "lease", "executor", "expires")}

    def task(self, token: str) -> dict:
        """Return only the explicitly reviewed packet, never raw station text."""
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._checked(c, token)
            packet = json.loads(row["packet"])
            return {"job_id": row["job"], "task": packet["task"], "files": sorted(packet["files"])}

    def read(self, token: str, path: str) -> str:
        path = _file_path(path)
        with self.station.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._checked(c, token)
            files = json.loads(row["packet"])["files"]
            if path not in files:
                raise PermissionError("File is outside executor grant")
            return files[path]
