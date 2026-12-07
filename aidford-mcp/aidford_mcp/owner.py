"""The owner's full access through the remote MCP (MCP-114).

Whatever the owner does in Projects with the owner's own Work key, a chat on the owner's connection can do here with
the same key, and Core decides each action exactly as for Projects:
- create projects (Core project_create: a new project in its own space, owned by the owner);
- drop a card without a clear project into the common inbox, and later move a card to another project;
- the autopilot buttons of a card: hand it over, start it, approve its plan, take it back (as Projects does them);
- the project's workflow and settings (rules, fields and the rest of Projects' settings);
- the autopilot feed: read it and send a board the owner's commands.
Card actions themselves (start, answer, verify, accept, pause, trash, merge, ...) are aidford_card. Key values
(Core «Ключи») are not served: a chat never receives a secret.
"""
from __future__ import annotations
import hashlib
import json
import re
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from aidford_core.memory import Conflict

from .canonical_tools import signed
from .privacy import guard, strings

COMMAND = re.compile(r"[A-Za-z0-9_-]{8,80}\Z")
QUEUE = "queued"
# CODE-144: a plan only the owner may let run waits for the owner's own comment, exactly this mark with the plan's key.
APPROVED = "[aidford-approve:"
OWNER_TAG = "только-с-владельцем"
STEPS = ("hand_over", "start", "approve", "take_back")
MOVED_TO = "Перенесена в проект «%s»: %s"
MOVED_FROM = "Перенесена из проекта «%s»."


def owner(g):
    """The owner's actor of this server. Caller labels are not credentials: the host binds it."""
    if not g.trusted or not getattr(g, "explicit_session", False):
        raise PermissionError("administrator-bound session required")
    return g.authority.owner(g.session.id)


def command_id(value):
    if not isinstance(value, str) or not COMMAND.fullmatch(value):
        raise ValueError("command_id: a stable ID of 8 to 80 letters, digits, '_' or '-'; reuse it to retry the same request")
    return value


def closed(c):
    from aidford_core.work.workflow import DEFAULT
    spec = c.get("workflow") or DEFAULT
    return bool(c.get("done") or c.get("closed") or c["status"] in spec["done"] or c["status"] in spec["archive"])


def leased(c):
    return (c.get("lease") or {}).get("expires", 0) > time.time()


def create_project(g, title, cid):
    guard(title)
    return g.authority.create_project(title, owner(g), command_id(cid))


def inbox_card(g, title, description, mode, cid):
    """A card in the owner's common inbox, which is created on first use."""
    who = owner(g)
    if mode not in ("manual", "bot"):
        raise ValueError("mode: manual (the owner's own card) or bot (for the autopilot, not started)")
    if not isinstance(title, str) or not title.strip() or len(title) > 500:
        raise ValueError("title: 1 to 500 characters")
    guard(title, description or "")
    a = g.authority
    project = a.inbox(who)
    row = a.check(project)
    card = a.work(who).create(row["space"], row["path"], title.strip(), description or "", mode, None, command_id=command_id(cid))
    return {"project": project, "card": card}


def move(g, project, path, version, to_project, cid):
    """Copy a card into another project and archive the original with a note where it went (Core has no move
    between spaces). The copy keeps title, description, checklist, tags, fields, priority, dates and assignee, starts
    in the target's first column, and a not-started autopilot card is handed over again; comments, history, links and
    attachments stay with the original. Every step has its own ID derived from command_id, so a retry finishes it."""
    from aidford_core.work.tracker_ops import create_from_snapshot, snapshot
    from aidford_core.work.workflow import DEFAULT, WorkflowError, check
    who = owner(g)
    cid = command_id(cid)
    a = g.authority
    if to_project == project:
        raise ValueError("the card is already in that project")
    target = a.check(to_project)
    t = a.tracker(project, who)
    ref = a.ref(project, path)
    src = t.get(ref.space_id, ref.path)
    noted = any(e.get("id") == cid + "-moved" for e in src.get("events") or [])
    if not noted and src["version"] != version:
        raise Conflict("the card changed; read it again")
    if src.get("trashed_at"):
        raise ValueError("restore the card from the trash first")
    if src["mode"] == "bot" and src["execution"] not in ("idle", "cancelled"):
        raise ValueError("the autopilot has this card: cancel it or take it back first")
    if leased(src):
        raise PermissionError("card is leased by %s; act after the lease ends" % (src.get("lease") or {}).get("actor"))
    spec = src.get("workflow") or DEFAULT
    archive = spec["archive"][0] if spec["archive"] else None
    if archive and src["status"] != archive and not noted:
        try:
            check(spec, src["status"], archive, "human", src["execution"], src["mode"])
        except WorkflowError as e:
            raise ValueError("this card cannot be archived from its column (%s); move it first" % e) from None
    copy = create_from_snapshot(t, target["space"], target["path"], snapshot(src), None, cid + "-copy")
    if src["mode"] == "bot" and copy["mode"] != "bot":
        copy = t.command(copy["space"], copy["path"], copy["version"], "hand_over", {}, "human", cid + "-handover", who)
    copy = t.command(copy["space"], copy["path"], copy["version"], "comment",
                     signed(g, "comment", {"text": MOVED_FROM % project}), "human", cid + "-from", who)
    src = t.command(ref.space_id, ref.path, src["version"], "comment",
                    signed(g, "comment", {"text": MOVED_TO % (to_project, copy["path"])}), "human", cid + "-moved", who)
    if archive and src["status"] != archive:
        src = t.command(ref.space_id, ref.path, src["version"], "move", {"status": archive}, "human", cid + "-archive", who)
    return {"from": {"project": project, "path": src["path"], "status": src["status"], "version": src["version"]},
            "to": {"project": to_project, "path": copy["path"], "title": copy["title"], "status": copy["status"],
                   "mode": copy["mode"], "version": copy["version"]}}


def plan_key(card):
    """CODE-144 (the factory's plan_key): this very plan; a new plan needs a new approval."""
    return hashlib.sha256(json.dumps(card.get("criteria") or [], ensure_ascii=False).encode()).hexdigest()[:16]


def approval(card):
    return APPROVED + plan_key(card) + "]"


def flow(g, project, path, step, version, cid):
    """The autopilot buttons of a card in Projects (PRJ-118, PRJ-120, CORE-148, CODE-144), with the same checks:
    hand_over «Отдать автопилоту», start «Запустить», approve «Одобрить план», take_back «Вернуть в ручные»."""
    if step not in STEPS:
        raise ValueError("step: " + ", ".join(STEPS))
    who = owner(g)
    cid = command_id(cid)
    a = g.authority
    t = a.tracker(project, who)
    ref = a.ref(project, path)
    c = t.get(ref.space_id, ref.path)
    if c.get("trashed_at"):
        raise ValueError("restore the card from the trash first")

    def do(action, data, suffix, expected=version):
        # The first command uses the version the owner saw, so a card changed since then is refused by Core.
        return t.command(ref.space_id, ref.path, expected, action, data, "human", cid + ":" + suffix, who)

    if step == "hand_over":
        if c["mode"] != "bot":
            if closed(c):
                raise ValueError("done or archived card")
            if c["execution"] != "idle":
                raise ValueError("idle card required")
            return do("hand_over", {}, "hand-over")
        if c["execution"] == "accepted":
            raise ValueError("the autopilot already accepted the card")
        if c["execution"] == "idle":
            return c
        if c["execution"] != "cancelled":
            raise ValueError("the autopilot already has the card")
        return do("reopen", {}, "reopen")
    if step == "take_back":
        if c["mode"] != "bot":
            return c
        if closed(c):
            raise ValueError("done or archived card")
        if c["execution"] not in ("idle", "cancelled") or leased(c):
            raise ValueError("the autopilot has the card: cancel it first")
        return do("take_back", {}, "take-back")
    if c["mode"] != "bot":
        raise ValueError("manual card: hand it over to the autopilot first (step hand_over)")
    if step == "start":
        from aidford_core.work.workflow import DEFAULT, WorkflowError, check
        state = c["execution"]
        if state == "shaping" and c["status"] == QUEUE:
            return c
        if state == "accepted":
            raise ValueError("the autopilot already accepted the card")
        if state == "cancelled":
            raise ValueError("cancelled card: hand it over again first (step hand_over reopens it)")
        if state not in ("idle", "shaping"):
            raise ValueError("the autopilot already has the card")
        spec = c.get("workflow") or DEFAULT
        if QUEUE not in spec["states"]:
            raise ValueError("the card's workflow has no queue state")
        if c["status"] != QUEUE:
            try:
                check(spec, c["status"], QUEUE, "human", "shaping", "bot")
            except WorkflowError as e:
                raise ValueError(str(e)) from None
        if state == "idle" and not t.dependencies_ready(c):
            raise ValueError("a dependency is not accepted or not reachable")
        expected = version
        if state == "idle":
            c = do("start", {}, "start")
            expected = c["version"]
        if c["status"] != QUEUE:
            c = do("move", {"status": QUEUE}, "queue", expected)
        return c
    # approve: the factory counts only the owner's own comment whose whole text is the plan's mark.
    if c["execution"] != "running" or not c.get("criteria") or closed(c):
        raise ValueError("no plan waits for approval")
    mark = approval(c)
    if any(x.get("role") == "human" and not x.get("retracted") and x.get("text") == mark for x in c.get("comments") or []):
        return c
    if c["version"] != version:
        raise Conflict("the plan changed; read the card again")
    if OWNER_TAG not in (c.get("tags") or []) and mark not in asked(g):
        raise ValueError("no plan waits for the owner's approval")
    if leased(c):
        raise PermissionError("an executor holds the card; act after its lease ends")
    return do("comment", {"text": mark}, "approve")


def post(registry, endpoint, body):
    """Core's other owner endpoints (/v1/autopilot) with the owner's Work credential, as Projects calls them."""
    from aidford_core.remote import NoRedirect
    req = Request(registry.url.rsplit("/", 1)[0] + "/" + endpoint, json.dumps(body).encode(),
                  {"Content-Type": "application/json", "Authorization": "Bearer " + registry.credential})
    try:
        with build_opener(NoRedirect()).open(req, timeout=20) as r:
            return json.load(r)
    except HTTPError as e:
        if e.code in (401, 403):
            raise PermissionError(endpoint + ": access denied") from None
        if e.code == 404:
            raise FileNotFoundError(endpoint + ": not on this Core") from None
        if e.code == 409:
            raise Conflict(endpoint + ": conflict") from None
        if e.code == 422:
            raise ValueError(endpoint + ": invalid request") from None
        raise RuntimeError(endpoint + " unavailable") from None


def feed(g, after=0):
    t = g.authority.work(owner(g))
    if not hasattr(t.r, "credential"):
        raise PermissionError("the autopilot feed needs a remote Core")
    if type(after) is not int or after < 0:
        raise ValueError("after: a cursor from an earlier read, 0 for the start")
    return t.r, post(t.r, "autopilot", {"operation": "read", "after": after})


def asked(g):
    """The approving marks the boards asked the owner for (an owner-only plan's needs_you names its exact mark)."""
    try:
        _, x = feed(g)
    except (PermissionError, FileNotFoundError, ValueError, RuntimeError, OSError):
        return set()
    return {m for e in x.get("events") or [] if isinstance(e, dict)
            for m in re.findall(r"\[aidford-approve:[0-9a-f]{16}\]", str(e.get("text") or ""))}


def autopilot(g, operation, board=None, action=None, card=None, cid=None, after=0, plan=None):
    """Read the autopilot feed (boards, their cards and executors, events) or send a board the owner's command."""
    if operation == "read":
        return feed(g, after)[1]
    if operation != "command":
        raise ValueError("operation: read or command")
    r, x = feed(g)
    spaces = {b.get("board"): b.get("space") for b in x.get("boards") or [] if isinstance(b, dict)}
    if not isinstance(board, str) or not spaces.get(board):
        raise FileNotFoundError("unknown board; read the feed for its boards")
    body = {"operation": "command", "space_id": spaces[board], "board": board, "action": action, "card": card,
            "command_id": command_id(cid)}
    if plan is not None:
        body["plan"] = plan
    return post(r, "autopilot", body)


def project_settings(g, project, operation, version=None, cid=None, action=None, data=None, spec=None):
    """The project's workflow and Projects settings, as Projects reads and changes them."""
    who = owner(g)
    a = g.authority
    row = a.check(project)
    r = a.tracker(project, who).r
    if not hasattr(r, "work_call"):
        raise PermissionError("project settings need a remote Core")
    if operation == "read":
        return r.work_call("project_config", row["space"], row["path"])
    guard(*strings(data or {}), *strings(spec or {}))
    if operation == "workflow":
        if not isinstance(spec, dict):
            raise ValueError("spec: the whole workflow (read it first)")
        return r.work_call("set_workflow", row["space"], row["path"], expected=version, command_id=command_id(cid),
                           data={"spec": spec}, expected_role="human")
    if operation == "settings":
        if not isinstance(action, str) or not action:
            raise ValueError("action: the settings change, as Projects names it")
        return r.work_call("settings", row["space"], row["path"], expected=version, action=action, data=data or {},
                           command_id=command_id(cid), expected_role="human")
    raise ValueError("operation: read, workflow or settings")


def register(mcp, g):
    """The owner tools; build_server adds them when the server's actor is the owner's own Work key."""
    from mcp.types import ToolAnnotations
    reads = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    once = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    changes = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)

    @mcp.tool(annotations=once)
    def aidford_project_create(title: str, command_id: str) -> dict:
        """Create a project: its own Core space, owned by the owner, with a board; it shows up in Projects and in
        aidford_projects at once. title is the project's name (no \\ / : * ? " < > | # [ ]). command_id is a stable
        ID of this request (8-80 letters, digits, '_' or '-'); the same ID returns the same project."""
        return create_project(g, title, command_id)

    @mcp.tool(annotations=once)
    def aidford_inbox(title: str, command_id: str, description: str = "", mode: str = "manual") -> dict:
        """Put a card into the owner's common inbox («Входящие» in Projects) when it has no clear project. Created
        on first use. mode manual is the owner's own card, bot a card for the autopilot, not started. Move it to a
        project later with aidford_move_card. The same command_id returns the same card."""
        return inbox_card(g, title, description, mode, command_id)

    @mcp.tool(annotations=changes)
    def aidford_move_card(project: str, path: str, version: str, to_project: str, command_id: str) -> dict:
        """Move a card to another project: a copy in to_project (title, description, checklist, tags, fields,
        priority, dates; an autopilot card not started stays one), and the original archived with a comment where it
        went. Comments, history, links and attachments stay with the original. Not for a card the autopilot runs.
        A retry with the same command_id finishes the move."""
        return move(g, project, path, version, to_project, command_id)

    @mcp.tool(annotations=once)
    def aidford_card_flow(project: str, path: str, step: str, version: str, command_id: str) -> dict:
        """The autopilot buttons of a card in Projects, when the owner tells you: hand_over (give the card to the
        autopilot, not started), start (the owner's go-ahead: the planner plans it, the factory builds it), approve
        (let a plan that waits for the owner run) and take_back (a card the autopilot does not run becomes manual)."""
        return flow(g, project, path, step, version, command_id)

    @mcp.tool(annotations=changes)
    def aidford_project_settings(project: str, operation: str = "read", version: str | None = None,
                                 command_id: str | None = None, action: str | None = None, data: dict | None = None,
                                 spec: dict | None = None) -> dict:
        """The project's workflow and Projects settings. read returns both with their versions. workflow replaces
        the workflow with spec (the whole spec, version one higher) at version. settings applies one settings change
        (action and data as Projects sends them, for example a rule) at the settings version."""
        return project_settings(g, project, operation, version, command_id, action, data, spec)

    @mcp.tool(annotations=reads)
    def aidford_autopilot_feed(after: int = 0) -> dict:
        """The autopilot feed of Projects: each board's state, cards, executors and recent events (what needs the
        owner). after is the cursor of an earlier read."""
        return autopilot(g, "read", after=after)

    @mcp.tool(annotations=once)
    def aidford_autopilot_command(board: str, action: str, command_id: str, card: str | None = None,
                                  plan: str | None = None) -> dict:
        """Send a board the owner's command from the autopilot feed, when the owner tells you: approve, send_once,
        pause or retry a card (card is its ID; approve may name the plan) or executor_on/executor_off (card is the
        executor's ID)."""
        return autopilot(g, "command", board, action, card, command_id, plan=plan)
