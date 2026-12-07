"""JARVIS memory parity on top of Core (MCP-109): start brief, change feed, note check.

The rest of the JARVIS memory surface already exists as canonical tools
(aidford_memory, aidford_cards, aidford_card, aidford_plan_card); these three
fill the gaps. They need only the canonical Authority, so the laptop canonical
server and the remote server register the same functions.
"""
from __future__ import annotations
import sqlite3
from contextlib import closing
from pathlib import Path

from . import privacy

CLOSED = {"Готово", "Архив", "done", "archive"}
MAX_EVENTS = 200
MAX_FINDINGS = 300


class Cursors:
    """Change-feed position per signer and project; operational state, not memory."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as c, c:
            c.execute("CREATE TABLE IF NOT EXISTS cursors(key TEXT PRIMARY KEY, value INTEGER NOT NULL)")
        from .oauth import private_file
        private_file(self.path)

    def get(self, key):
        with closing(sqlite3.connect(self.path, timeout=10)) as c:
            row = c.execute("SELECT value FROM cursors WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key, value):
        with closing(sqlite3.connect(self.path, timeout=10)) as c, c:
            c.execute("INSERT OR REPLACE INTO cursors VALUES(?,?)", (key, int(value)))


def signer(g):
    s = getattr(g, "signer", None)
    return s() if callable(s) else g.session.id


def _cut(text, limit):
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "\n[truncated; read the note]"


def board(cards, per_column=12):
    """Columns in board order with counts; open columns also list card titles and paths."""
    from aidford_core.work.engine import LEGACY
    by = {}
    for c in cards:
        by.setdefault(str(c["properties"].get("status") or "(unset)"), []).append(c)
    order = [s for s in LEGACY if s in by] + sorted(s for s in by if s not in LEGACY)
    out = []
    for status in order:
        rows = sorted(by[status], key=lambda c: (c["properties"].get("pos") if isinstance(c["properties"].get("pos"), (int, float)) else float("inf"), c["path"]))
        column = {"status": status, "count": len(rows)}
        if status not in CLOSED:
            column["cards"] = [{"title": c["title"], "path": c["path"]} for c in rows[:per_column]]
            column["more"] = max(0, len(rows) - per_column)
        out.append(column)
    return out


def feed(a, cursors, key, project, since=None, advance=True):
    """Events after the cursor (stored per signer and project, or given); the first call starts the feed now."""
    if since is None:
        since = cursors.get(key)
        if since is None:
            latest = a.latest_change(project)
            if advance:
                cursors.set(key, latest)
            return {"events": [], "next_since": latest, "possibly_more": False,
                    "note": "The change feed starts now; later calls list what changed since this point."}
    events, cursor, more, pages = [], since, True, 0
    while more and pages < 10 and len(events) < MAX_EVENTS:
        page = a.changes(project, cursor)
        events += page["events"]
        more = page["possibly_more"] and page["next_since"] > cursor
        cursor = page["next_since"]
        pages += 1
    if len(events) > MAX_EVENTS:
        events = events[:MAX_EVENTS]
        cursor, more = events[-1]["seq"], True
    if advance:
        cursors.set(key, cursor)
    return {"events": events, "next_since": cursor, "possibly_more": more}


def brief(g, cursors, project):
    a = g.authority
    row = a.check(project)
    name = row["path"].rsplit("/", 1)[1]
    # MCP-114: a project found in Core's Work may keep its notes in a space this server's memory key does not reach.
    reachable = getattr(a, "notes_reachable", lambda project: True)(project)
    notes = {}
    for leaf, limit in ((name + ".md", 2000), ("Состояние.md", 8000)) if reachable else ():
        try:
            notes[leaf] = _cut(a.read(project, row["path"] + "/" + leaf)["text"], limit)
        except FileNotFoundError:
            pass
    who = signer(g)
    key = who + "|" + project
    pending = None
    if reachable and cursors.get(key) is not None:
        page = feed(a, cursors, key, project, advance=False)
        pending = {"since": cursors.get(key), "count": len(page["events"]), "possibly_more": page["possibly_more"]}
    out = {"project": project, "binding": a.binding(project), "signer": who, "rules": a.rules(), "notes": notes,
           "board": board(a.tasks(project)), "last_handoff": a.last_handoff(project) if reachable else None,
           "changes": pending,
           "next": "Follow the rules note. Name this chat with aidford_session, read with aidford_memory, act on cards "
                   "with aidford_card or aidford_plan_card, and finish with aidford_memory operation=handoff."}
    if not reachable:
        from .canonical import NOTES_ELSEWHERE
        out["notes_unreachable"] = NOTES_ELSEWHERE
        out["next"] = ("Follow the rules note. This project has cards only here: act on them with aidford_card or "
                       "aidford_plan_card, and leave the handoff in a comment on the card you worked on.")
    return out


def check(a, project, prefix=None):
    a.check(project)
    findings, checked = [], 0
    for row in a._notes(project):
        path = row["ref"]["path"]
        if prefix and not path.startswith(prefix):
            continue
        text = row["text"] if "text" in row else a.read(project, path)["text"]
        checked += 1
        findings += [{"path": path, "line": 0, "kind": kind} for _, kind in privacy.find(path.rsplit("/", 1)[-1])]
        findings += [{"path": path, "line": n, "kind": kind} for n, kind in privacy.find(text)]
        if len(findings) >= MAX_FINDINGS:
            break
    return {"project": project, "notes_checked": checked, "clean": not findings, "findings": findings[:MAX_FINDINGS]}


def register(mcp, g, cursors):
    if g.authority is None:
        return
    from mcp.types import ToolAnnotations
    reads = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    # The feed moves this signer's cursor: not read-only, not idempotent, never destructive.
    advances = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)

    @mcp.tool(annotations=reads)
    def aidford_brief(project: str) -> dict:
        """Start or resume work in one call: the owner's rules note for every AI, the project note and state, the board
        by column, the last handoff entry and how many changes are pending for this signer."""
        return brief(g, cursors, project)

    @mcp.tool(annotations=advances)
    def aidford_changes(project: str, since: int | None = None) -> dict:
        """What changed in the project's notes and cards since this signer's last call (or since the given cursor).
        The first call starts the feed. Events name path, time and Core principal; read the notes for content."""
        if since is not None and since < 0:
            raise ValueError("invalid cursor")
        return {"project": project, **feed(g.authority, cursors, signer(g) + "|" + project, project, since)}

    @mcp.tool(annotations=reads)
    def aidford_check(project: str, prefix: str | None = None) -> dict:
        """Find notes holding keys, places, phone numbers or e-mail addresses: path, line and kind, never the value.
        Use after bulk imports or edits made outside the MCP."""
        return check(g.authority, project, prefix)
