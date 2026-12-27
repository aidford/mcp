"""MCP-114 against a real Core service: projects come from Core's Work catalog, the owner's key creates projects, keeps
a common inbox, moves cards between projects and has the owner's whole Projects surface."""
import asyncio
import hashlib
import json
import socket
import threading
import time
from contextlib import contextmanager

import pytest
pytest.importorskip("aidford_core", reason="owner and remote modes need the private Core package")
from aidford_core.memory import Conflict
from aidford_core.remote import RemoteRegistry
from aidford_core.spaces import NoteRef, Principal, SpaceRegistry
from aidford_core.work import Tracker

from aidford_mcp import canonical, owner, remote
from aidford_mcp.canonical import INBOX, P, Authority
from aidford_mcp.oauth import RedirectPolicy
from test_oauth import Browser, Memory, Running, connect, identity

OWNER = "owner-web"
CALLBACK = "http://127.0.0.1:9/callback"


@contextmanager
def core_service(r, rows, tmp_path):
    import uvicorn
    from aidford_core.service import make_app
    (tmp_path / "bindings.json").write_text(json.dumps(rows))
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); sock.listen(128)
    url = "http://127.0.0.1:" + str(sock.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(make_app(r.root, tmp_path / "bindings.json"), log_level="error", access_log=False))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True); thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.05)
        assert server.started
        yield url
    finally:
        server.should_exit = True; thread.join(10); sock.close()


def vault(tmp_path):
    """The owner's home space with two project folders (only Alpha is in the key's explicit Work scope), a rules note
    outside any project, and owned project spaces Gamma and a second Alpha."""
    r = SpaceRegistry(tmp_path / "core"); me = Principal(subject="fixture"); t = Tracker(r, me)
    home = r.create(me, "shared", "Home")
    for name in ("Alpha", "Beta"):
        r.write(me, NoteRef(space_id=home.id, path=P + name + "/" + name + ".md"), "# " + name, "create")
    r.write(me, NoteRef(space_id=home.id, path=P + "Aidford/Правила.md"), "Rule one: be brief.", "create")
    gamma = t.project("Gamma")
    twin = t.project("Alpha")
    return r, me, t, home, gamma, twin


def policy_files(tmp_path, url, me, home, tokens, **extra):
    files = {}
    for name, body in [("memory", {"endpoint": url, "owner": tokens["memory"]}), ("binding", {"owner": me.subject}),
                       ("work", {"endpoint": url, "credential": tokens["owner"]})]:
        files[name] = tmp_path / (name + ".json"); files[name].write_text(json.dumps(body))
    work = str(files["work"])
    cfg = dict(schema=1, epoch="fixture", projects={"Alpha": {"space": home.id, "path": P + "Alpha"}},
               owner_connection=str(files["memory"]), owner_binding=str(files["binding"]),
               connection_id=Authority._connection(url, me.subject),
               server_authority=RemoteRegistry(url, tokens["memory"]).call("authority"),
               work_profiles={"reader": work, "actors": {OWNER: {"profile": work, "role": "human"}},
                              "planner": {"actor": OWNER, "profile": work, "role": "human"}}, **extra)
    policy = tmp_path / "remote-authority.json"
    policy.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf8")
    return policy, cfg


def rows_for(me, home, tokens):
    digest = lambda k: hashlib.sha256(tokens[k].encode()).hexdigest()
    return [dict(subject=me.subject, digest=digest("memory"), spaces=[home.id], capabilities=["read", "write"]),
            dict(subject=me.subject, digest=digest("owner"), spaces=[home.id], capabilities=["read", "write"],
                 work_role="human", work_actor=OWNER, work_projects=[P + "Alpha"], work_owned_projects=True)]


TOKENS = {"memory": "1" * 48, "owner": "2" * 48}


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setattr(canonical, "RETRY", 0)
    r, me, t, home, gamma, twin = vault(tmp_path)
    with core_service(r, rows_for(me, home, TOKENS), tmp_path) as url:
        policy, cfg = policy_files(tmp_path, url, me, home, TOKENS)
        yield dict(r=r, me=me, t=t, home=home, gamma=gamma, twin=twin, url=url, policy=policy, cfg=cfg, tmp=tmp_path)


def test_projects_come_from_core_without_a_policy_edit(served, monkeypatch):
    s = served
    a = Authority.for_core(s["policy"])
    found = a.projects()
    twin = "Alpha · " + s["twin"]["space"][:8]
    assert set(found) == {"Alpha", "Gamma", twin}  # Beta is outside the key's Work scope
    assert found["Alpha"]["source"] == "policy" and found["Gamma"]["source"] == "core"
    assert a.check(twin) == {"space": s["twin"]["space"], "path": P + "Alpha"}
    # Cards of a found project work through Work; its notes live in its own space, out of the memory key's reach.
    card = s["t"].create(s["gamma"]["space"], s["gamma"]["path"], "In Gamma")
    assert [c["title"] for c in a.tasks("Gamma")] == ["In Gamma"]
    assert a.notes_reachable("Alpha") and not a.notes_reachable("Gamma")
    with pytest.raises(PermissionError, match="own Core space"):
        a.read("Gamma", P + "Gamma/Gamma.md")
    # A project created in Projects is served at once, by name.
    made = s["t"].project("Delta")
    assert a.check("Delta")["space"] == made["space"]
    with pytest.raises(PermissionError, match="explicit known project"):
        a.check("Nowhere")
    # The rules note is read from the memory key's own space even though it is in no project.
    g = remote.CoreGateway(a, OWNER)
    from aidford_mcp.parity import Cursors, brief
    out = brief(g, Cursors(s["tmp"] / "cursors.sqlite"), "Gamma")
    assert out["rules"]["text"] == "Rule one: be brief." and out["notes"] == {} and out["notes_unreachable"]
    assert out["board"][0]["cards"][0]["title"] == "In Gamma" and out["last_handoff"] is None
    # The deployment check lists the found projects and the ones whose notes it cannot read.
    env = {"AIDFORD_MCP_POLICY": str(s["policy"]), "AIDFORD_MCP_STATE": str(s["tmp"] / "state"),
           "AIDFORD_MCP_PUBLIC_URL": "https://mcp.example.invalid", "AIDFORD_MCP_ACCESS_TEAM": "https://t.cloudflareaccess.com",
           "AIDFORD_MCP_ACCESS_AUD": "aud", "AIDFORD_MCP_OWNER_EMAILS": "owner@example.invalid", "AIDFORD_MCP_ACTOR": OWNER}
    monkeypatch.setattr(remote.AccessIdentity, "keys_reachable", lambda self: True)
    report = remote.check(remote.RemoteConfig(env))
    assert report["ok"] and report["owner_access"] and "Delta" in report["projects"]
    assert set(report["discovery"]["notes_unreachable"]) == {"Gamma", "Delta", twin}
    # exclude keeps folders out of the catalog in every space; discover=false keeps the policy's own projects only.
    cfg = dict(s["cfg"], exclude=[P + "Gamma", P + "alpha"])
    s["policy"].write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf8")
    assert set(Authority.for_core(s["policy"]).projects()) == {"Alpha", "Delta"}
    for bad in (["Gamma"], P + "Gamma", [P]):
        s["policy"].write_text(json.dumps(dict(s["cfg"], exclude=bad), ensure_ascii=False), encoding="utf8")
        with pytest.raises(ValueError):
            Authority.for_core(s["policy"])
    cfg = dict(s["cfg"], discover=False)
    s["policy"].write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf8")
    assert set(Authority.for_core(s["policy"]).projects()) == {"Alpha"}
    with pytest.raises(PermissionError, match="explicit known project"):
        Authority.for_core(s["policy"]).check("Gamma")


def test_owner_creates_projects_keeps_an_inbox_and_moves_cards(served):
    s = served
    a = Authority.for_core(s["policy"])
    g = remote.CoreGateway(a, OWNER)
    made = owner.create_project(g, "Concept", "create-concept-1")
    assert made["project"] == "Concept" and a.check("Concept")["space"] == made["space"]
    assert owner.create_project(g, "Concept", "create-concept-1")["space"] == made["space"]
    for bad in ("a/b", " padded", "x" * 118):
        with pytest.raises(ValueError):
            owner.create_project(g, bad, "create-bad-0001")
    with pytest.raises(ValueError, match="command_id"):
        owner.create_project(g, "Other", "short")
    assert a.inbox(OWNER, create=False) is None
    first = owner.inbox_card(g, "A thought without a project", "Some words", "manual", "inbox-card-0001")
    assert first["project"] == INBOX and first["card"]["status"] == "inbox" and first["card"]["mode"] == "manual"
    assert owner.inbox_card(g, "A thought without a project", "Some words", "manual", "inbox-card-0001")["card"]["path"] == first["card"]["path"]
    bot = owner.inbox_card(g, "For the autopilot", "", "bot", "inbox-card-0002")["card"]
    spaces = [x["space"] for x in Tracker(s["r"], s["me"]).catalog() if x["path"] == P + INBOX]
    assert len(spaces) == 1  # one inbox, created once
    with pytest.raises(PermissionError):
        owner.inbox_card(g, "Call +1 202 555 0143", "", "manual", "inbox-card-0003")
    # Move: a copy in the project, the original archived with a note where it went.
    card = first["card"]
    moved = owner.move(g, INBOX, card["path"], card["version"], "Concept", "move-card-0001")
    assert moved["to"]["project"] == "Concept" and moved["from"]["status"] == "archive"
    copy = a.card("Concept", moved["to"]["path"])
    assert copy["title"] == "A thought without a project" and copy["description"] == "Some words"
    assert copy["comments"][-1]["text"].startswith("Перенесена из")
    original = a.card(INBOX, card["path"])
    assert moved["to"]["path"] in original["comments"][-1]["text"] and original["status"] == "archive"
    # A retry with the same ID finishes nothing twice.
    again = owner.move(g, INBOX, card["path"], card["version"], "Concept", "move-card-0001")
    assert again["to"]["path"] == moved["to"]["path"] and len(a.card(INBOX, card["path"])["comments"]) == len(original["comments"])
    with pytest.raises(Conflict):  # the card changed since this version was read
        owner.move(g, INBOX, card["path"], card["version"], "Concept", "move-card-0002")
    # A not-started autopilot card stays one.
    moved = owner.move(g, INBOX, bot["path"], bot["version"], "Alpha", "move-card-0003")
    assert moved["to"]["mode"] == "bot" and a.card("Alpha", moved["to"]["path"])["execution"] == "idle"


def test_card_flow_settings_and_the_autopilot_feed(served):
    s = served
    a = Authority.for_core(s["policy"])
    g = remote.CoreGateway(a, OWNER)
    alpha = a.check("Alpha")
    card = s["t"].create(alpha["space"], alpha["path"], "Build it")
    handed = owner.flow(g, "Alpha", card["path"], "hand_over", card["version"], "flow-card-0001")
    assert handed["mode"] == "bot" and handed["execution"] == "idle"
    started = owner.flow(g, "Alpha", card["path"], "start", handed["version"], "flow-card-0002")
    assert started["execution"] == "shaping" and started["status"] == "queued"
    with pytest.raises(ValueError, match="no plan waits"):
        owner.flow(g, "Alpha", card["path"], "approve", started["version"], "flow-card-0003")
    # A plan only the owner may let run: the exact mark, unsigned, as the owner.
    tagged = s["t"].command(alpha["space"], card["path"], started["version"], "properties", {"tags": [owner.OWNER_TAG]}, "human", "tag")
    planned = s["t"].command(alpha["space"], card["path"], tagged["version"], "plan", {"criteria": ["works"]}, "human", "plan")
    approved = owner.flow(g, "Alpha", card["path"], "approve", planned["version"], "flow-card-0004")
    assert approved["comments"][-1]["text"] == owner.approval(planned) and approved["comments"][-1]["actor"] == OWNER
    assert owner.flow(g, "Alpha", card["path"], "approve", planned["version"], "flow-card-0004")["version"] == approved["version"]
    with pytest.raises(ValueError, match="cancel it first"):
        owner.flow(g, "Alpha", card["path"], "take_back", approved["version"], "flow-card-0005")
    idle = s["t"].create(alpha["space"], alpha["path"], "Later", mode="bot")
    assert owner.flow(g, "Alpha", idle["path"], "take_back", idle["version"], "flow-card-0006")["mode"] == "manual"
    with pytest.raises(ValueError, match="step"):
        owner.flow(g, "Alpha", idle["path"], "merge", idle["version"], "flow-card-0007")
    # Workflow and settings, as Projects reads and changes them.
    config = owner.project_settings(g, "Alpha", "read")
    assert {"spec", "version", "settings"} <= set(config)
    spec = dict(config["spec"], version=config["spec"]["version"] + 1)
    owner.project_settings(g, "Alpha", "workflow", config["version"], "workflow-0001", spec=spec)
    assert owner.project_settings(g, "Alpha", "read")["spec"]["version"] == spec["version"]
    # The autopilot feed: read it; a command needs a board it knows.
    assert "boards" in owner.autopilot(g, "read")
    with pytest.raises(FileNotFoundError, match="unknown board"):
        owner.autopilot(g, "command", "nowhere", "pause", "card-1", "command-0001")


def test_owner_tools_need_the_owner_key(served):
    s = served
    a = Authority.for_core(s["policy"])
    for who in ("someone-else",):
        with pytest.raises(PermissionError):
            owner.create_project(remote.CoreGateway(a, who), "Nope", "create-nope-01")
    names = lambda m: {x.name for x in asyncio.run(m.list_tools())}
    tools = {"aidford_project_create", "aidford_inbox", "aidford_move_card", "aidford_card_flow",
             "aidford_project_settings", "aidford_autopilot_feed", "aidford_autopilot_command"}
    full = remote.build_server(a, OWNER, "https://mcp.example.invalid", s["tmp"] / "state", identity(), RedirectPolicy([CALLBACK]))
    assert tools <= names(full) and "aidford_inbox" in full.instructions
    plain = remote.build_server(a, "remote-bot", "https://mcp.example.invalid", s["tmp"] / "plain", identity(), RedirectPolicy([CALLBACK]))
    assert not tools & names(plain) and "aidford_inbox" not in plain.instructions


def test_a_chat_drops_a_card_into_the_inbox_over_oauth(served):
    s = served
    a = Authority.for_core(s["policy"])

    def build(url):
        return remote.build_server(a, OWNER, url, s["tmp"] / "state", identity(), RedirectPolicy([CALLBACK]))

    async def session(c):
        before = json.loads((await c.call_tool("aidford_projects", {})).content[0].text)
        put = await c.call_tool("aidford_inbox", {"title": "Commercial concept", "command_id": "chat-inbox-0001"})
        after = json.loads((await c.call_tool("aidford_projects", {})).content[0].text)
        cards = json.loads((await c.call_tool("aidford_cards", {"project": INBOX})).content[0].text)
        return before, put, after, cards

    with Running(build) as srv:
        before, put, after, cards = connect(srv.url, Browser(), Memory(), session)
    assert before["owner_access"] and INBOX not in before["projects"] and "Gamma" in before["projects"]
    assert not put.isError, put
    assert after["inbox"] == INBOX and INBOX in after["projects"]
    gamma = next(x for x in after["details"] if x["project"] == "Gamma")
    assert gamma["source"] == "core" and gamma["notes"] == "unreachable"
    assert [c["title"] for c in cards["cards"]] == ["Commercial concept"]
