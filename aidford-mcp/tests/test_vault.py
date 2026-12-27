"""MCP-115: project "vault" is the owner's whole vault (his home space) for aidford_memory read, search and write.
Project notes stay bound to their project, unknown projects are still refused, and folders closed to AI are refused
in every operation."""
import json

import pytest
pytest.importorskip("aidford_core", reason="owner and remote modes need the private Core package")
from aidford_core.memory import Conflict
from aidford_core.spaces import NoteRef, Principal, SpaceRegistry

from aidford_mcp import canonical, remote
from aidford_mcp.canonical import P, VAULT, Authority
from aidford_mcp.oauth import RedirectPolicy
from test_oauth import Browser, Memory, Running, connect, identity
from test_owner_access import CALLBACK, OWNER, TOKENS, core_service, policy_files, rows_for

NOTE = "Знания/Example/Working.md"
CLOSED = ("System/Note.md", "system/Note.md", "Ключница/Note.md", "Знания/Ключница/Note.md", "Знания/Ключница.md",
          "Ключи/Note.md", "ключи/Note.md", "Ключи.md")


def home_space(tmp_path):
    """A home space with a project folder, notes outside projects, and closed folders that Core itself would serve."""
    r = SpaceRegistry(tmp_path / "core"); me = Principal(subject="owner")
    home = r.create(me, "shared", "Home")
    for path, text in ((P + "Alpha/Alpha.md", "# Alpha\nlighthouse in a project"),
                       ("Поток/2026-01-01.md", "A day note."),
                       ("Ключница/Note.md", "lighthouse behind the keys"),
                       ("Ключи/Note.md", "lighthouse in the keys folder")):
        r.write(me, NoteRef(space_id=home.id, path=path), text, "create")
    return r, me, home


def authority(tmp_path, r, me, projects, **extra):
    policy = tmp_path / "authority.json"
    policy.write_text(json.dumps(dict(schema=1, epoch="e", projects=projects, **extra), ensure_ascii=False), encoding="utf8")
    return Authority.for_core(policy, r, me), policy


def test_vault_reads_writes_and_searches_notes_outside_projects(tmp_path):
    r, me, home = home_space(tmp_path)
    a, _ = authority(tmp_path, r, me, {"Alpha": {"space": home.id, "path": P + "Alpha"}})
    assert a.binding(VAULT) == {"authority_epoch": "e", "registry_id": None, "space": home.id, "path": "",
                                "source": "Core", "project": VAULT}
    made = a.write(VAULT, NOTE, "Prefer short answers near the lighthouse.", "create", signer="chat-one")
    assert made["text"].startswith("Prefer short answers") and "_— chat-one, " in made["text"]
    note = a.read(VAULT, NOTE)
    assert note["version"] == made["version"]
    more = a.write(VAULT, NOTE, "One more line.", "append", note["version"], signer="chat-one")
    assert "Prefer short answers" in more["text"] and "One more line." in more["text"]
    with pytest.raises(Conflict):
        a.write(VAULT, NOTE, "stale", "replace", note["version"])
    a.write(VAULT, "Top.md", "A note at the vault root.", "create")
    assert a.read(VAULT, "Поток/2026-01-01.md")["text"] == "A day note."
    # Work owns only project task folders: a folder of that name elsewhere holds plain notes.
    a.write(VAULT, "Поток/Задачи/List.md", "A plain list.", "create")
    assert a.read(VAULT, "Поток/Задачи/List.md")["text"] == "A plain list."
    # Search covers the notes outside projects; project notes and closed folders are left out.
    assert [x["path"] for x in a.search(VAULT, "lighthouse")] == [NOTE]
    assert a.search(VAULT, "  ") == []


class VaultCore:
    """A remote Core's /v1/vault on a local port: records each request, answers search with the given results, or
    404 like a Core without the vault API."""
    def __init__(self, results=None):
        import http.server, threading
        self.requests = []; outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append({"path": self.path, "auth": self.headers["Authorization"], "body": body})
                out = json.dumps({"space": body["space_id"], "stamp": "s", "total": len(results or []),
                                  "results": results or []}).encode()
                self.send_response(404 if results is None else 200)
                self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(out)))
                self.end_headers(); self.wfile.write(out)

            def log_message(self, *args):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d/v1/spaces" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown(); self.server.server_close()


class RemoteLike:
    """The local registry seen as a remote Core: url and credential, as RemoteRegistry has them."""
    def __init__(self, r, url):
        self.r, self.url, self.credential = r, url, "memory-key"

    def __getattr__(self, name):
        return getattr(self.r, name)


def test_vault_search_uses_cores_vault_api(tmp_path):
    """The spaces search re-reads every note of the space before it answers (a minute of Core on the owner's vault),
    so over a remote Core the vault search goes to Core's vault API; a Core without it (404) gets the spaces search."""
    r, me, home = home_space(tmp_path)
    a, _ = authority(tmp_path, r, me, {"Alpha": {"space": home.id, "path": P + "Alpha"}})
    a.write(VAULT, NOTE, "Prefer short answers near the lighthouse.", "create")
    hits = [{"path": P + "Alpha/Alpha.md", "excerpt": "lighthouse in a project"},
            {"path": "Ключница/Note.md", "excerpt": "behind the keys"},
            {"path": NOTE, "kind": "note", "title": "Working", "version": "v", "excerpt": "near the lighthouse"}]
    core = VaultCore(hits)
    try:
        a.r = RemoteLike(r, core.url)
        assert a.search(VAULT, "lighthouse") == [{"path": NOTE, "excerpt": "near the lighthouse"}]
    finally:
        core.close()
    assert core.requests == [{"path": "/v1/vault", "auth": "Bearer memory-key",
                              "body": {"operation": "search", "space_id": home.id, "query": "lighthouse",
                                       "limit": canonical.VAULT_HITS}}]
    old = VaultCore(None)
    try:
        a.r = RemoteLike(r, old.url)
        assert [x["path"] for x in a.search(VAULT, "lighthouse")] == [NOTE]
    finally:
        old.close()
    assert [x["path"] for x in old.requests] == ["/v1/vault"]


def test_vault_refuses_closed_folders_and_project_notes(tmp_path):
    r, me, home = home_space(tmp_path)
    a, _ = authority(tmp_path, r, me, {"Alpha": {"space": home.id, "path": P + "Alpha"}})
    for path in CLOSED:
        with pytest.raises(PermissionError, match="closed to AI"):
            a.read(VAULT, path)
        with pytest.raises(PermissionError, match="closed to AI"):
            a.write(VAULT, path, "text", "create")
    # A project's notes stay bound to that project.
    for path in (P + "Alpha/Alpha.md", "проекты/Alpha/Alpha.md"):
        with pytest.raises(PermissionError, match="use project 'Alpha'"):
            a.read(VAULT, path)
    with pytest.raises(PermissionError, match="project notes go through their project"):
        a.write(VAULT, P + "Elsewhere/New.md", "text", "create")
    for bad in ("../Note.md", "/Знания/Note.md", "./Знания/Note.md", "", None):
        with pytest.raises(PermissionError, match="relative note path"):
            a.read(VAULT, bad)
    # Listing the whole vault, its brief, handoff, cards and the change feed stay project-only.
    for call in (lambda: a.list(VAULT), lambda: a.brief(VAULT), lambda: a.handoff(VAULT, "done"),
                 lambda: a.tasks(VAULT), lambda: a.changes(VAULT, 0)):
        with pytest.raises(PermissionError, match="takes only aidford_memory read, search and write"):
            call()


def test_projects_are_unchanged_and_vault_needs_one_home(tmp_path):
    r, me, home = home_space(tmp_path)
    a, policy = authority(tmp_path, r, me, {"Alpha": {"space": home.id, "path": P + "Alpha"}})
    a.write(VAULT, NOTE, "outside", "create")
    # An existing project still reaches only its own folder.
    with pytest.raises(PermissionError, match="outside canonical project"):
        a.read("Alpha", NOTE)
    with pytest.raises(PermissionError, match="outside canonical project"):
        a.write("Alpha", "Поток/New.md", "text", "create")
    assert a.write("Alpha", P + "Alpha/New.md", "inside", "create")["text"] == "inside"
    assert [x["path"] for x in a.search("Alpha", "lighthouse")] == [P + "Alpha/Alpha.md"]
    # Unknown projects are still refused.
    with pytest.raises(PermissionError, match="explicit known project required"):
        a.check("Nowhere")
    with pytest.raises(PermissionError, match="explicit known project required"):
        a.read("Nowhere", NOTE)
    # "vault" is reserved: never a policy project, and a Core folder of that name gets its space suffix.
    assert set(a._name([{"space": "ab" * 16, "path": P + VAULT}])) == {VAULT + " · abababab"}
    with pytest.raises(PermissionError, match="reserved"):
        authority(tmp_path, r, me, {VAULT: {"space": home.id, "path": P + "Alpha"}})
    # Without one home space the vault is refused with a clear message; home_space names it.
    other = r.create(me, "shared", "Other")
    r.write(me, NoteRef(space_id=other.id, path=P + "Beta/Beta.md"), "# Beta", "create")
    projects = {"Alpha": {"space": home.id, "path": P + "Alpha"}, "Beta": {"space": other.id, "path": P + "Beta"}}
    split, _ = authority(tmp_path, r, me, projects)
    assert split.vault_entry()["available"] is False
    with pytest.raises(PermissionError, match="no single home space"):
        split.binding(VAULT)
    with pytest.raises(PermissionError, match="no single home space"):
        split.read(VAULT, NOTE)
    named, _ = authority(tmp_path, r, me, projects, home_space=home.id)
    assert named.vault_entry() == {"available": True, "meaning": canonical.VAULT_MEANING}
    assert named.read(VAULT, NOTE)["text"] == "outside"


def test_vault_over_the_remote_mcp(tmp_path, monkeypatch):
    """ChatGPT and Claude over the remote server: the same vault through RemoteRegistry and the MCP tools."""
    monkeypatch.setattr(canonical, "RETRY", 0)
    r = SpaceRegistry(tmp_path / "core"); me = Principal(subject="fixture")
    home = r.create(me, "shared", "Home")
    r.write(me, NoteRef(space_id=home.id, path=P + "Alpha/Alpha.md"), "# Alpha\nlighthouse in a project", "create")
    r.write(me, NoteRef(space_id=home.id, path="Ключница/Note.md"), "lighthouse behind the keys", "create")
    with core_service(r, rows_for(me, home, TOKENS), tmp_path) as url:
        policy, _ = policy_files(tmp_path, url, me, home, TOKENS)
        a = Authority.for_core(policy)

        def build(server_url):
            return remote.build_server(a, OWNER, server_url, tmp_path / "state", identity(), RedirectPolicy([CALLBACK]))

        async def session(c):
            async def call(name, **args):
                res = await c.call_tool(name, args)
                return res.isError, res.content[0].text
            out = {"projects": await call("aidford_projects"),
                   "named": await call("aidford_session", project=VAULT, chat_id="vault-chat-01"),
                   "write": await call("aidford_memory", project=VAULT, operation="write", path=NOTE,
                                       text="Prefer short answers near the lighthouse.", mode="create"),
                   "read": await call("aidford_memory", project=VAULT, operation="read", path=NOTE),
                   "search": await call("aidford_memory", project=VAULT, operation="search", query="lighthouse"),
                   "list": await call("aidford_memory", project=VAULT, operation="list"),
                   "brief": await call("aidford_brief", project=VAULT),
                   "cards": await call("aidford_cards", project=VAULT),
                   "alpha": await call("aidford_memory", project="Alpha", operation="read", path=NOTE),
                   "project_note": await call("aidford_memory", project=VAULT, operation="read", path=P + "Alpha/Alpha.md"),
                   "unknown": await call("aidford_memory", project="Nowhere", operation="read", path=NOTE)}
            for path in ("System/Note.md", "Ключница/Note.md", "Ключи/Note.md"):
                out[path] = await call("aidford_memory", project=VAULT, operation="read", path=path)
            return out

        with Running(build) as srv:
            out = connect(srv.url, Browser(), Memory(), session)
    listed = json.loads(out["projects"][1])
    assert VAULT in listed["projects"] and "Alpha" in listed["projects"] and "outside projects" in listed["vault"]
    assert not out["named"][0], out["named"]
    for key in ("write", "read", "search"):
        assert not out[key][0], out[key]
    written = json.loads(out["write"][1])
    assert written["binding"]["project"] == VAULT and written["binding"]["space"] == home.id
    text = json.loads(out["read"][1])["result"]["text"]
    assert text.startswith("Prefer short answers") and "_— " + OWNER + " / vault-chat-01, " in text
    assert [x["path"] for x in json.loads(out["search"][1])["result"]] == [NOTE]
    assert out["list"][0] and "takes only aidford_memory read, search and write" in out["list"][1]
    assert out["brief"][0] and out["cards"][0]
    assert out["alpha"][0] and "outside canonical project" in out["alpha"][1]
    assert out["project_note"][0] and "use project 'Alpha'" in out["project_note"][1]
    assert out["unknown"][0] and "explicit known project required" in out["unknown"][1]
    for path in ("System/Note.md", "Ключница/Note.md", "Ключи/Note.md"):
        assert out[path][0] and "closed to AI" in out[path][1], (path, out[path])
    # The note is in the owner's vault, where his other notes are.
    assert r.read(me, NoteRef(space_id=home.id, path=NOTE))["text"] == text
