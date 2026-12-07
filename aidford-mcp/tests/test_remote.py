"""Remote MCP over Core (MCP-108): only Core tools, behind owner OAuth."""
import json
import pytest
from aidford_core.spaces import SpaceRegistry, Principal
from aidford_core.work import Tracker
from aidford_mcp.canonical import Authority
from aidford_mcp.oauth import RedirectPolicy
from aidford_mcp.remote import RemoteConfig, build_server
from test_oauth import Browser, Memory, Running, connect, identity

CALLBACK = "http://127.0.0.1:9/callback"


def core(tmp_path):
    r = SpaceRegistry(tmp_path / "core"); p = Principal(subject="owner"); t = Tracker(r, p)
    pr = t.project("Demo")
    card = t.create(pr["space"], pr["path"], "Bot card", mode="bot")
    card = t.command(card["space"], card["path"], card["version"], "start", {}, "human", "start-one")
    policy = tmp_path / "remote-authority.json"
    policy.write_text(json.dumps({"schema": 1, "epoch": "epoch-one", "projects": {"Demo": {"space": pr["space"], "path": pr["path"]}}}))
    return r, p, t, pr, card, policy


def test_core_only_policy_has_no_repository(tmp_path):
    r, p, t, pr, card, policy = core(tmp_path)
    a = Authority.for_core(policy, r, p)
    assert a.binding("Demo")["path"] == pr["path"]
    policy.write_text(json.dumps({"schema": 1, "epoch": "e", "projects": {"Demo": {"space": pr["space"], "path": pr["path"], "repo": "x"}}}))
    with pytest.raises(PermissionError):
        Authority.for_core(policy, r, p)


def test_remote_tools_over_oauth(tmp_path):
    r, p, t, pr, card, policy = core(tmp_path)
    a = Authority.for_core(policy, r, p)

    def build(url):
        return build_server(a, "remote-bot", url, tmp_path / "state", identity(), RedirectPolicy([CALLBACK]))

    async def session(s):
        names = {x.name for x in (await s.list_tools()).tools}
        assert {"aidford_projects", "aidford_memory", "aidford_cards", "aidford_card", "aidford_plan_card"} <= names
        # No repository, shell, job or browser tool exists on the server.
        assert not names & {"aidford_run_task", "aidford_report_task", "aidford_run", "read_file", "write_file", "memory_write", "browser_create"}
        out = {}
        for name, args in [("aidford_projects", {}),
                           ("aidford_memory", {"project": "Demo", "operation": "write", "path": pr["path"] + "/Note.md", "text": "first", "mode": "create"}),
                           ("aidford_memory", {"project": "Demo", "operation": "handoff", "text": "done: remote fixture"}),
                           ("aidford_memory", {"project": "Demo", "operation": "brief"}),
                           ("aidford_cards", {"project": "Demo"}),
                           ("aidford_card", {"project": "Demo", "path": card["path"], "operation": "command", "version": card["version"],
                                             "action": "claim", "data": {"ttl": 120}, "command_id": "remote-claim"}),
                           ("aidford_memory", {"project": "Other", "operation": "list"})]:
            res = await s.call_tool(name, args)
            out.setdefault(name, []).append(res)
        return out

    with Running(build) as srv:
        out = connect(srv.url, Browser(), Memory(), session)
    projects = json.loads(out["aidford_projects"][0].content[0].text)
    assert projects["projects"] == ["Demo"] and projects["mode"] == "remote"
    assert all(not x.isError for x in out["aidford_memory"][:3]), out["aidford_memory"]
    assert "done: remote fixture" in out["aidford_memory"][2].content[0].text
    assert json.loads(out["aidford_cards"][0].content[0].text)["total_cards"] == 1
    claimed = out["aidford_card"][0]
    assert not claimed.isError and json.loads(claimed.content[0].text)["lease"]["actor"] == "remote-bot"
    assert out["aidford_memory"][3].isError


def test_devices_are_opt_in_and_audited_with_the_chat(tmp_path, monkeypatch):
    """MCP-113 on the real remote server: Core tools plus the owner's attached laptop."""
    import asyncio
    from aidford_mcp import device_relay
    from test_device_relay import Attached, enrolled
    monkeypatch.setattr(device_relay, "POLL_WAIT", 1.0)
    monkeypatch.setenv("AIDFORD_DEVICE_WORKDIR", str(tmp_path))
    r, p, t, pr, card, policy = core(tmp_path)
    a = Authority.for_core(policy, r, p)
    plain = build_server(a, "remote-bot", "http://127.0.0.1:9", tmp_path / "plain", identity(), RedirectPolicy([CALLBACK]))
    assert not {x.name for x in asyncio.run(plain.list_tools())} & device_relay.TOOLS and not hasattr(plain, "devices")

    def build(url):
        return build_server(a, "remote-bot", url, tmp_path / "state", identity(), RedirectPolicy([CALLBACK]), devices=True)

    async def session(s):
        await s.call_tool("aidford_session", {"project": "Demo", "chat_id": "phone-chat-1"})
        for _ in range(100):
            status = json.loads((await s.call_tool("laptop_status", {})).content[0].text)
            if status["devices"][0]["attached"]:
                break
            await asyncio.sleep(.1)
        names = {x.name for x in (await s.list_tools()).tools}
        return names, await s.call_tool("laptop_list_dir", {})

    with Running(build) as srv:
        device = enrolled(srv, tmp_path)
        with Attached(device):
            names, listed = connect(srv.url, Browser(), Memory(), session)
    assert device_relay.TOOLS <= names and "aidford_memory" in names
    assert not listed.isError and json.loads(listed.content[0].text)["path"] == str(tmp_path)
    row = srv.mcp.devices.store.audit_rows()[0]
    assert row["chat"] == "phone-chat-1" and row["tool"] == "list_dir" and row["state"] == "succeeded"


def test_config_requires_https_origin_and_access(tmp_path):
    env = {"AIDFORD_MCP_POLICY": "p.json", "AIDFORD_MCP_STATE": "s", "AIDFORD_MCP_PUBLIC_URL": "https://mcp.example.invalid",
           "AIDFORD_MCP_ACCESS_TEAM": "https://t.cloudflareaccess.com", "AIDFORD_MCP_ACCESS_AUD": "aud",
           "AIDFORD_MCP_OWNER_EMAILS": "owner@example.invalid"}
    c = RemoteConfig(env)
    assert c.resource == "https://mcp.example.invalid/mcp" and c.port == 18531 and c.actor is None and not c.devices
    assert RemoteConfig({**env, "AIDFORD_MCP_DEVICES": "on"}).devices and not RemoteConfig({**env, "AIDFORD_MCP_DEVICES": "off"}).devices
    with pytest.raises(ValueError):
        RemoteConfig({**env, "AIDFORD_MCP_DEVICES": "yes please"})
    for key, value in [("AIDFORD_MCP_PUBLIC_URL", "http://mcp.example.invalid"), ("AIDFORD_MCP_PUBLIC_URL", "https://mcp.example.invalid/mcp"),
                       ("AIDFORD_MCP_ACCESS_AUD", ""), ("AIDFORD_MCP_PORT", "80")]:
        with pytest.raises(ValueError):
            RemoteConfig({**env, key: value})


def test_check_against_core_service(tmp_path, monkeypatch):
    """The deployment check and remote authority against a real Core HTTP service."""
    import hashlib, socket, threading, time
    import uvicorn
    from aidford_core.remote import RemoteRegistry
    from aidford_core.service import make_app
    from aidford_mcp import remote
    r = SpaceRegistry(tmp_path / "core"); owner = Principal(subject="fixture"); t = Tracker(r, owner)
    pr = t.project("Demo")
    card = t.create(pr["space"], pr["path"], "Task", mode="bot")
    card = t.command(card["space"], card["path"], card["version"], "start", {}, "human", "start")
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); sock.listen(128)
    url = "http://127.0.0.1:" + str(sock.getsockname()[1])
    tokens = {k: str(i) * 48 for i, k in enumerate(("memory", "reader", "bot"), 1)}
    rows = []
    for k, v in tokens.items():
        row = dict(subject=owner.subject, digest=hashlib.sha256(v.encode()).hexdigest(), spaces=[pr["space"]],
                   capabilities=["read"] if k == "reader" else ["read", "write"])
        if k != "memory":
            row.update(work_role="human" if k == "reader" else "bot", work_actor="reader" if k == "reader" else "remote-bot", work_projects=[pr["path"]])
        rows.append(row)
    (tmp_path / "bindings.json").write_text(json.dumps(rows))
    server = uvicorn.Server(uvicorn.Config(make_app(r.root, tmp_path / "bindings.json"), log_level="error", access_log=False))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True); thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.05)
        files = {}
        for name, body in [("memory", {"endpoint": url, "owner": tokens["memory"]}), ("owner", {"owner": owner.subject}),
                           ("reader", {"endpoint": url, "credential": tokens["reader"]}), ("bot", {"endpoint": url, "credential": tokens["bot"]})]:
            files[name] = tmp_path / (name + ".json"); files[name].write_text(json.dumps(body))
        policy = tmp_path / "remote-authority.json"
        policy.write_text(json.dumps(dict(schema=1, epoch="fixture", projects={"Demo": {"space": pr["space"], "path": pr["path"]}},
                                          owner_connection=str(files["memory"]), owner_binding=str(files["owner"]),
                                          connection_id=Authority._connection(url, owner.subject),
                                          server_authority=RemoteRegistry(url, tokens["memory"]).call("authority"),
                                          work_profiles={"reader": str(files["reader"]), "actors": {"remote-bot": str(files["bot"])}}), ensure_ascii=False), encoding="utf8")
        env = {"AIDFORD_MCP_POLICY": str(policy), "AIDFORD_MCP_STATE": str(tmp_path / "state"), "AIDFORD_MCP_PUBLIC_URL": "https://mcp.example.invalid",
               "AIDFORD_MCP_ACCESS_TEAM": "https://t.cloudflareaccess.com", "AIDFORD_MCP_ACCESS_AUD": "aud",
               "AIDFORD_MCP_OWNER_EMAILS": "owner@example.invalid", "AIDFORD_MCP_ACTOR": "remote-bot"}
        monkeypatch.setattr(remote.AccessIdentity, "keys_reachable", lambda self: True)
        report = remote.check(remote.RemoteConfig(env))
        assert report["ok"] and report["projects"] == ["Demo"] and report["work_actor"] and not report["work_planner"]
        assert tokens["memory"] not in json.dumps(report)
        a = Authority.for_core(policy)
        assert a.remote and a.tasks("Demo")[0]["path"] == card["path"]
        g = remote.CoreGateway(a, "remote-bot")
        from aidford_mcp.canonical_tools import actor
        assert actor(g, "Demo") == "remote-bot"
        claimed = a.command("Demo", card["path"], card["version"], "claim", {"ttl": 120}, actor(g, "Demo"), "remote-claim")
        assert claimed["lease"]["actor"] == "remote-bot"
        with pytest.raises(PermissionError):
            actor(remote.CoreGateway(a, "unapproved"), "Demo")
    finally:
        server.should_exit = True; thread.join(10); sock.close()


def test_owner_key_reads_acts_and_plans(tmp_path, monkeypatch):
    """One human owner Work key serves reader, actor and planner (MCP-111), held to the owner surface."""
    import hashlib, socket, threading, time
    import uvicorn
    from aidford_core.remote import RemoteRegistry
    from aidford_core.service import make_app
    from aidford_mcp import remote
    from aidford_mcp.canonical_tools import actor
    r = SpaceRegistry(tmp_path / "core"); owner = Principal(subject="fixture"); t = Tracker(r, owner)
    pr = t.project("Demo")
    note = t.create(pr["space"], pr["path"], "Manual", mode="manual")
    ready = t.create(pr["space"], pr["path"], "Ready", mode="bot")
    ready = t.command(ready["space"], ready["path"], ready["version"], "start", {}, "human", "start-ready")
    leased = t.create(pr["space"], pr["path"], "Leased", mode="bot")
    leased = t.command(leased["space"], leased["path"], leased["version"], "start", {}, "human", "start-leased")
    leased = t.command(leased["space"], leased["path"], leased["version"], "claim", {"ttl": 120}, "bot", "claim-leased", "worker")
    idle = t.create(pr["space"], pr["path"], "Idle", mode="bot")
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); sock.listen(128)
    url = "http://127.0.0.1:" + str(sock.getsockname()[1])
    tokens = {"memory": "1" * 48, "owner": "2" * 48}
    rows = [dict(subject=owner.subject, digest=hashlib.sha256(tokens["memory"].encode()).hexdigest(), spaces=[pr["space"]], capabilities=["read", "write"]),
            dict(subject=owner.subject, digest=hashlib.sha256(tokens["owner"].encode()).hexdigest(), spaces=[pr["space"]], capabilities=["read", "write"],
                 work_role="human", work_actor="owner-web", work_projects=[pr["path"]])]
    (tmp_path / "bindings.json").write_text(json.dumps(rows))
    server = uvicorn.Server(uvicorn.Config(make_app(r.root, tmp_path / "bindings.json"), log_level="error", access_log=False))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True); thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.05)
        files = {}
        for name, body in [("memory", {"endpoint": url, "owner": tokens["memory"]}), ("binding", {"owner": owner.subject}),
                           ("work", {"endpoint": url, "credential": tokens["owner"]})]:
            files[name] = tmp_path / (name + ".json"); files[name].write_text(json.dumps(body))
        work = str(files["work"])
        cfg = dict(schema=1, epoch="fixture", projects={"Demo": {"space": pr["space"], "path": pr["path"]}},
                   owner_connection=str(files["memory"]), owner_binding=str(files["binding"]),
                   connection_id=Authority._connection(url, owner.subject),
                   server_authority=RemoteRegistry(url, tokens["memory"]).call("authority"),
                   work_profiles={"reader": work, "actors": {"owner-web": {"profile": work, "role": "human"}},
                                  "planner": {"actor": "owner-web", "profile": work, "role": "human"}})
        policy = tmp_path / "remote-authority.json"
        policy.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf8")
        env = {"AIDFORD_MCP_POLICY": str(policy), "AIDFORD_MCP_STATE": str(tmp_path / "state"), "AIDFORD_MCP_PUBLIC_URL": "https://mcp.example.invalid",
               "AIDFORD_MCP_ACCESS_TEAM": "https://t.cloudflareaccess.com", "AIDFORD_MCP_ACCESS_AUD": "aud",
               "AIDFORD_MCP_OWNER_EMAILS": "owner@example.invalid", "AIDFORD_MCP_ACTOR": "owner-web"}
        monkeypatch.setattr(remote.AccessIdentity, "keys_reachable", lambda self: True)
        report = remote.check(remote.RemoteConfig(env))
        assert report["ok"] and report["work_reader"] and report["work_actor"] == "human" and report["work_planner"]
        assert tokens["owner"] not in json.dumps(report)
        a = Authority.for_core(policy)
        assert len(a.tasks("Demo")) == 4
        who = actor(remote.CoreGateway(a, "owner-web"), "Demo")
        note = a.command("Demo", note["path"], note["version"], "comment", {"text": "from chat"}, who, "owner-comment")
        assert note["comments"][-1]["role"] == "human" and note["comments"][-1]["actor"] == "owner-web"
        note = a.command("Demo", note["path"], note["version"], "move", {"status": "done"}, who, "owner-move")
        assert note["status"] == "done"
        # Owner decisions, executor leases and destructive changes stay in Projects.
        for card, action in [(idle, "start"), (note, "trash"), (ready, "claim"), (ready, "answer")]:
            with pytest.raises(PermissionError, match="stays with the owner"):
                a.command("Demo", card["path"], card["version"], action, {}, who, "denied-" + action)
        # A human key needs no lease, so it waits for a running executor's.
        with pytest.raises(PermissionError, match="leased by worker"):
            a.command("Demo", leased["path"], leased["version"], "comment", {"text": "x"}, who, "leased-comment")
        with pytest.raises(PermissionError, match="leased by worker"):
            a.planning_call("Demo", "command", "leased-plan", leased["path"], leased["version"], "comment", {"text": "x"})
        with pytest.raises(PermissionError, match="bot executor"):
            a.executor_card("Demo", ready["path"], who)
        # Planning with the owner key keeps the planner's rules.
        draft = a.planning_call("Demo", "create", "draft", data={"title": "Draft", "mode": "bot"})
        assert draft["title"] == "Draft" and draft["execution"] == "idle" and not draft.get("done")
        with pytest.raises(PermissionError, match="drafts only"):
            a.planning_call("Demo", "create", "queued", data={"title": "Queued", "status": "done"})
        with pytest.raises(PermissionError):
            a.planning_call("Demo", "command", "start-draft", draft["path"], draft["version"], "start", {})
        planned = a.planning_call("Demo", "command", "plan", ready["path"], ready["version"], "plan", {"criteria": ["tests pass"]})
        assert planned["execution"] == "running" and planned["criteria"] == ["tests pass"]
        with pytest.raises(PermissionError, match="draft"):
            a.planning_call("Demo", "command", "late-edit", planned["path"], planned["version"], "edit", {"title": "Late"})
        # Only bot and human roles are accepted for actors; the policy is checked at load.
        cfg["work_profiles"]["actors"]["owner-web"]["role"] = "verifier"
        policy.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf8")
        with pytest.raises(PermissionError, match="Work identity"):
            Authority.for_core(policy)
    finally:
        server.should_exit = True; thread.join(10); sock.close()
