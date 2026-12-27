"""JARVIS memory parity on Core (MCP-109)."""
import asyncio, json, time
import pytest
pytest.importorskip("aidford_core", reason="owner and remote modes need the private Core package")
from aidford_core.spaces import SpaceRegistry, Principal, NoteRef
from aidford_core.work import Tracker
from aidford_mcp.canonical import Authority
from aidford_mcp.canonical_tools import lease_guard
from aidford_mcp import parity, remote
from aidford_mcp.canonical import unsigned
from aidford_mcp.oauth import RedirectPolicy
from aidford_mcp.remote import build_server
from test_oauth import Browser, Memory, Running, connect, identity

RULES = "Проекты/Aidford/Правила.md"
STATE = "Состояние.md"


def core(tmp_path, rules_note=None):
    r = SpaceRegistry(tmp_path / "core"); p = Principal(subject="owner"); t = Tracker(r, p)
    rules = t.project("Aidford")
    pr = t.project("Demo")
    r.write(p, NoteRef(space_id=rules["space"], path=RULES), "# Rules\n\nWork through cards.", "create")
    r.write(p, NoteRef(space_id=pr["space"], path=pr["path"] + "/" + STATE), "Current state: fixture.", "create")
    card = t.create(pr["space"], pr["path"], "Bot card", mode="bot")
    card = t.command(card["space"], card["path"], card["version"], "start", {}, "human", "start-one")
    t.create(pr["space"], pr["path"], "Manual card")
    cfg = {"schema": 1, "epoch": "e", "projects": {"Aidford": {"space": rules["space"], "path": rules["path"]},
                                                   "Demo": {"space": pr["space"], "path": pr["path"]}}}
    if rules_note:
        cfg["rules_note"] = rules_note
    policy = tmp_path / "policy.json"; policy.write_text(json.dumps(cfg))
    return Authority.for_core(policy, r, p), r, p, t, pr, card


def test_signed_writes_handoff_and_privacy(tmp_path):
    a, r, p, t, pr, card = core(tmp_path)
    n = a.write("Demo", pr["path"] + "/Note.md", "first line", "create", signer="bot / chat-one")
    assert n["text"].startswith("first line\n\n_— bot / chat-one, ") and n["text"].rstrip().endswith("UTC_")
    a.handoff("Demo", "did one", signer="bot / chat-one")
    a.handoff("Demo", "did two", signer="bot / chat-two")
    last = a.last_handoff("Demo")
    assert last.startswith("## ") and "UTC — bot / chat-two" in last and "did two" in last and "did one" not in last
    for bad in ("call me at +1 202 555 0143", "mail owner@mailbox.test", "point 12.34567, 45.67891",
                "key ghp_" + "a" * 30, "https://maps.google.com/maps?q=12.3,45.6"):
        with pytest.raises(PermissionError, match="Not written"):
            a.write("Demo", pr["path"] + "/Note.md", bad, "append", signer="bot")
        with pytest.raises(PermissionError):
            a.handoff("Demo", bad, signer="bot")
    # A replace-write of a signed note carries exactly one signature: the old trailing ones are dropped.
    n = a.read("Demo", pr["path"] + "/Note.md")
    stale = n["text"] + "\n\n_— old, 2026-01-01 00:00 UTC_\n"
    again = a.write("Demo", pr["path"] + "/Note.md", stale, "replace", n["version"], signer="bot / chat-two")
    assert again["text"].startswith("first line\n\n_— bot / chat-two, ") and again["text"].count("UTC_") == 1


def test_unsigned_keeps_signatures_inside_the_text():
    inner = "a\n\n_— x, 2026-01-01 00:00 UTC_\n\nb"
    assert unsigned(inner) == inner
    assert unsigned(inner + "\n_— y, z, 2026-01-02 00:00 UTC_\n\n_— w, 2026-01-03 00:00 UTC_  \n") == inner


def test_rules_note(tmp_path):
    a = core(tmp_path)[0]
    assert a.rules() == {"path": RULES, "text": "# Rules\n\nWork through cards."}
    b = core(tmp_path / "x", rules_note="Проекты/Elsewhere/R.md")[0]
    assert "outside" in b.rules()["error"]


def test_change_feed_and_brief(tmp_path):
    a, r, p, t, pr, card = core(tmp_path)
    cursors = parity.Cursors(tmp_path / "cursors.sqlite")
    from types import SimpleNamespace
    g = SimpleNamespace(authority=a, session=SimpleNamespace(id="bot"), signer=lambda: "bot / chat-one")
    raw = r.changes(p, pr["space"], 0)
    latest = a.latest_change("Demo")
    while raw["possibly_more"]:
        raw = r.changes(p, pr["space"], raw["next_since"])
    assert latest == raw["next_since"] > 0
    first = parity.feed(a, cursors, "k", "Demo")
    assert first["events"] == [] and first["next_since"] == latest
    a.write("Demo", pr["path"] + "/Later.md", "later", "create", signer="bot")
    a.write("Aidford", "Проекты/Aidford/Other.md", "other project", "create", signer="bot")
    b = parity.brief(g, cursors, "Demo")
    assert b["rules"]["text"].startswith("# Rules") and b["notes"][STATE] == "Current state: fixture."
    assert b["changes"] is None  # this signer has not started a feed yet
    cursors.set("bot / chat-one|Demo", latest)
    b = parity.brief(g, cursors, "Demo")
    assert b["changes"]["count"] == 1 and cursors.get("bot / chat-one|Demo") == latest  # brief does not advance
    columns = {c["status"]: c for c in b["board"]}
    assert sum(c["count"] for c in b["board"]) == 2 and all("cards" in c for c in columns.values())
    second = parity.feed(a, cursors, "k", "Demo")
    assert [e["path"] for e in second["events"]] == [pr["path"] + "/Later.md"]
    assert parity.feed(a, cursors, "k", "Demo")["events"] == []


def test_check_lists_places_not_values(tmp_path):
    a, r, p, t, pr, card = core(tmp_path)
    r.write(p, NoteRef(space_id=pr["space"], path=pr["path"] + "/Contacts.md"), "ok\nphone +1 202 555 0143\nmail someone@mailbox.test", "create")
    out = parity.check(a, "Demo")
    found = [(f["path"].rsplit("/", 1)[1], f["line"], f["kind"]) for f in out["findings"]]
    assert ("Contacts.md", 2, "phone number") in found and ("Contacts.md", 3, "e-mail address") in found
    assert "123 45" not in json.dumps(out) and not out["clean"]


def test_comment_waits_for_lease(tmp_path):
    a, r, p, t, pr, card = core(tmp_path)
    c = a.command("Demo", card["path"], card["version"], "claim", {"ttl": 120}, "bot", "claim-one")
    with pytest.raises(PermissionError, match="leased by bot"):
        lease_guard(a, "Demo", c["path"])
    a.command("Demo", c["path"], c["version"], "release", {}, "bot", "release-one")
    lease_guard(a, "Demo", c["path"])


def test_unnamed_sessions_sign_and_read_apart(tmp_path):
    a = core(tmp_path)[0]
    mcp = build_server(a, "remote-bot", "http://127.0.0.1:9", tmp_path / "state", identity(),
                       RedirectPolicy(["http://127.0.0.1:9/callback"]))
    g = mcp.gateway

    class Session:
        pass
    one, two = Session(), Session()
    sign = lambda s: remote._call(s, g.signer, (), {})
    # Each MCP session signs (and keys its change-feed cursor) apart, named or not.
    assert sign(one) == sign(one) != sign(two) and sign(one).startswith("remote-bot / session-")
    remote._call(two, g.name_chat, ("chat-fixture-2",), {})
    assert sign(two) == "remote-bot / chat-fixture-2" and g.signer() == "remote-bot"
    hints = {t.name: t.annotations for t in asyncio.run(mcp.list_tools())}
    assert hints["aidford_brief"].readOnlyHint and hints["aidford_check"].readOnlyHint
    assert hints["aidford_changes"].readOnlyHint is False and hints["aidford_session"].readOnlyHint is False


def test_remote_parity_tools(tmp_path):
    a, r, p, t, pr, card = core(tmp_path)

    def build(url):
        return build_server(a, "remote-bot", url, tmp_path / "state", identity(), RedirectPolicy(["http://127.0.0.1:9/callback"]))

    async def session(s):
        out = []
        for name, args in [("aidford_session", {"project": "Demo", "chat_id": "chat-fixture-1"}),
                           ("aidford_changes", {"project": "Demo"}),
                           ("aidford_memory", {"project": "Demo", "operation": "handoff", "text": "remote handoff"}),
                           ("aidford_memory", {"project": "Demo", "operation": "write", "path": pr["path"] + "/N.md", "text": "mail me: someone@mailbox.test", "mode": "create"}),
                           ("aidford_brief", {"project": "Demo"}),
                           ("aidford_changes", {"project": "Demo"}),
                           ("aidford_check", {"project": "Demo"})]:
            out.append(await s.call_tool(name, args))
        return out

    with Running(build) as srv:
        named, start, handoff, private, brief, changes, check = connect(srv.url, Browser(), Memory(), session)
    data = lambda res: json.loads(res.content[0].text)
    assert data(start)["events"] == [] and data(named)["signer"] == "remote-bot / chat-fixture-1"
    assert not handoff.isError and private.isError and "Not written" in private.content[0].text
    b = data(brief)
    assert b["signer"] == "remote-bot / chat-fixture-1" and "remote-bot / chat-fixture-1" in b["last_handoff"]
    assert b["rules"]["path"] == RULES and b["board"] and b["changes"]["count"] == 1
    assert [e["path"] for e in data(changes)["events"]] == [pr["path"] + "/HANDOFF.md"]
    assert data(check)["clean"]
