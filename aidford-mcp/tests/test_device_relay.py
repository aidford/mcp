"""The owner's devices on the remote MCP (MCP-113): enrollment, signed device requests, relay and audit.

Needs no Core: a real device loop (device.py) talks to a real owner_server() over HTTP.
"""
import asyncio
import hashlib
import json
import os
import re
import subprocess
import threading
import time

import httpx
import jwt
import pytest
from aidford_mcp import device_relay, oauth
from aidford_mcp.device import DEVICE_PATH, Device, b64url, enroll, run as device_run
from aidford_mcp.device_relay import TOOLS, DeviceRelay
from aidford_mcp.oauth import RedirectPolicy, owner_server
from test_oauth import Browser, Memory, Running, assertion, connect, identity

CB = "http://127.0.0.1:9/callback"
SHELL = "pwsh" if os.name == "nt" else "bash"
SLEEP = "Start-Sleep 30" if SHELL == "pwsh" else "sleep 30"


@pytest.fixture(autouse=True)
def quick(monkeypatch, tmp_path):
    monkeypatch.setattr(device_relay, "POLL_WAIT", 1.0)
    monkeypatch.setattr(device_relay, "ATTACH_GRACE", 2.0)
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("AIDFORD_DEVICE_WORKDIR", str(tmp_path / "work"))


def owner():
    return {"cf-access-jwt-assertion": assertion()}


def build(tmp_path):
    def make(url):
        relay = DeviceRelay(tmp_path / "state", url)
        mcp = owner_server("Fixture", "fixture", url, tmp_path / "state", identity(), RedirectPolicy([CB]),
                           device_consent=relay.consent)
        relay.attach(mcp)
        return mcp
    return make


def start_enrollment(srv, home, name="laptop"):
    device, lines, done = Device(home), [], {}
    thread = threading.Thread(target=lambda: done.setdefault(
        "ok", enroll(device, srv.url, name, open_browser=False, poll=0.2, out=lines.append)), daemon=True)
    thread.start()
    for _ in range(200):
        if lines:
            break
        time.sleep(0.05)
    url = re.search(r"(http\S+\?device=\S+)", lines[0]).group(1)
    code = re.search(r"code there: (\S+)", lines[0]).group(1)
    return device, thread, done, url, code


def decide(c, url, code, decision="approve", headers=None):
    page = c.get(url, headers=owner())
    csrf = re.search(r"name=csrf value='([^']+)'", page.text).group(1)
    return c.post(url, headers=owner() if headers is None else headers, data={"csrf": csrf, "code": code, "decision": decision})


def enrolled(srv, tmp_path, name="laptop"):
    device, thread, done, url, code = start_enrollment(srv, tmp_path / ("home-" + name), name)
    with httpx.Client(trust_env=False) as c:
        assert decide(c, url, code).status_code == 200
    thread.join(20)
    assert done["ok"] and device.enrolled()
    return device


class Attached:
    """The device loop of device.py in a thread, as `aidford-mcp device run` runs it."""

    def __init__(self, device):
        self.device, self.stop = device, threading.Event()
        self.thread = threading.Thread(target=device_run, args=(device, self.stop), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(20)


def signed_post(c, srv, device, path, payload=None, body=None, token=None):
    body = body if body is not None else json.dumps(payload or {}).encode()
    token = token or device.sign(path, body)
    return c.post(srv.url + path, content=body, headers={"authorization": "AidfordDevice " + token}), token, body


def text(result):
    return json.loads(result.content[0].text) if not result.isError else result.content[0].text


def test_enrollment_needs_the_owner_and_the_code(tmp_path):
    with Running(build(tmp_path)) as srv, httpx.Client(trust_env=False) as c:
        device, thread, done, url, code = start_enrollment(srv, tmp_path / "home")
        assert url.startswith(srv.url + "/oauth/consent?device=")
        assert c.get(url).status_code == 403  # Cloudflare Access proves the owner on this path
        page = c.get(url, headers=owner())
        assert page.status_code == 200 and "Attach device laptop?" in page.text and code not in page.text
        assert page.headers["x-frame-options"] == "DENY" and page.headers["cache-control"] == "no-store"
        from aidford_mcp.device import fingerprint
        assert fingerprint(device.public_key()) in page.text
        csrf = re.search(r"name=csrf value='([^']+)'", page.text).group(1)
        assert c.post(url, data={"csrf": csrf, "code": code, "decision": "approve"}).status_code == 403
        assert c.post(url, headers=owner(), data={"csrf": "forged", "code": code, "decision": "approve"}).status_code == 400
        wrong = c.post(url, headers=owner(), data={"csrf": csrf, "code": "AAAA-AAAA", "decision": "approve"})
        assert wrong.status_code == 400 and "4 tries left" in wrong.text
        # Pending devices cannot poll; they may only ask for their status.
        poll, _, _ = signed_post(c, srv, device, DEVICE_PATH + "/poll")
        assert poll.status_code == 401
        done_page = c.post(url, headers=owner(), data={"csrf": csrf, "code": code.lower().replace("-", " "), "decision": "approve"})
        assert done_page.status_code == 200 and "Device attached" in done_page.text
        thread.join(20)
        assert done["ok"] and device.enrolled() and not device.config().get("pending")
        assert c.get(url, headers=owner()).status_code == 400  # approved once, never again
        listed = srv.mcp.devices.store.list()
        assert [(d["name"], d["status"]) for d in listed] == [("laptop", "approved")]


def test_denied_or_guessed_enrollment_attaches_nothing(tmp_path, monkeypatch):
    with Running(build(tmp_path)) as srv, httpx.Client(trust_env=False) as c:
        device, thread, done, url, code = start_enrollment(srv, tmp_path / "home")
        assert decide(c, url, code, "deny").status_code == 200
        thread.join(20)
        assert not done["ok"] and not device.enrolled()
        device, thread, done, url, code = start_enrollment(srv, tmp_path / "home2")
        page = c.get(url, headers=owner())
        csrf = re.search(r"name=csrf value='([^']+)'", page.text).group(1)
        for _ in range(device_relay.MAX_CODE_TRIES):
            c.post(url, headers=owner(), data={"csrf": csrf, "code": "AAAA-AAAA", "decision": "approve"})
        assert c.get(url, headers=owner()).status_code == 400  # too many wrong codes end the enrollment
        thread.join(20)
        assert not done["ok"] and srv.mcp.devices.store.approved() == []


def test_enrollment_input_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(device_relay, "MAX_PENDING", 3)
    key = b64url(bytes(32))
    with Running(build(tmp_path)) as srv, httpx.Client(trust_env=False) as c:
        enroll_url = srv.url + DEVICE_PATH + "/enroll"
        assert c.post(enroll_url, content=b"x" * 10000).status_code == 413
        for bad in ({"name": "laptop", "public_key": "short"}, {"name": "", "public_key": key}, {"public_key": key}, []):
            assert c.post(enroll_url, json=bad).status_code == 400, bad
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        for _ in range(5):
            raw = Ed25519PrivateKey.generate().public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            r = c.post(enroll_url, json={"name": "n‮" + "x" * 100, "platform": "win32", "public_key": b64url(raw)})
            assert r.status_code == 201 and re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}", r.json()["user_code"])
        rows = srv.mcp.devices.store.list()
        assert len(rows) == 3 and all(r["name"] == "n" + "x" * 39 and r["status"] == "pending" for r in rows)


def test_device_requests_are_signed_bound_and_single_use(tmp_path):
    with Running(build(tmp_path)) as srv, httpx.Client(trust_env=False) as c:
        device = enrolled(srv, tmp_path)
        ok, token, body = signed_post(c, srv, device, DEVICE_PATH + "/poll")
        assert ok.status_code == 204
        assert signed_post(c, srv, device, DEVICE_PATH + "/poll", token=token, body=body)[0].status_code == 401  # replay
        assert signed_post(c, srv, device, DEVICE_PATH + "/poll", body=b'{"x":1}',
                           token=device.sign(DEVICE_PATH + "/poll", b"{}"))[0].status_code == 401  # body swapped
        assert signed_post(c, srv, device, DEVICE_PATH + "/result", body=b"{}",
                           token=device.sign(DEVICE_PATH + "/poll", b"{}"))[0].status_code == 401  # other path
        other = device.sign(DEVICE_PATH + "/poll", b"{}", server="https://elsewhere.example.invalid")
        assert signed_post(c, srv, device, DEVICE_PATH + "/poll", body=b"{}", token=other)[0].status_code == 401
        now = int(time.time())
        stale = jwt.encode({"iss": device.device_id, "aud": srv.url + DEVICE_PATH, "iat": now - 600, "exp": now - 500,
                            "jti": "j" * 20, "htm": "POST", "htu": DEVICE_PATH + "/poll", "bh": hashlib.sha256(b"{}").hexdigest()},
                           device.key(), algorithm="EdDSA", headers={"kid": device.device_id})
        assert signed_post(c, srv, device, DEVICE_PATH + "/poll", body=b"{}", token=stale)[0].status_code == 401
        long_lived = jwt.encode({"iss": device.device_id, "aud": srv.url + DEVICE_PATH, "iat": now, "exp": now + 3600,
                                 "jti": "k" * 20, "htm": "POST", "htu": DEVICE_PATH + "/poll", "bh": hashlib.sha256(b"{}").hexdigest()},
                                device.key(), algorithm="EdDSA", headers={"kid": device.device_id})
        assert signed_post(c, srv, device, DEVICE_PATH + "/poll", body=b"{}", token=long_lived)[0].status_code == 401
        stranger = Device(tmp_path / "stranger")
        stranger.new_key()
        forged = stranger.sign(DEVICE_PATH + "/poll", b"{}", device_id=device.device_id, server=srv.url)
        assert signed_post(c, srv, device, DEVICE_PATH + "/poll", body=b"{}", token=forged)[0].status_code == 401
        assert c.post(srv.url + DEVICE_PATH + "/poll", content=b"{}").status_code == 401
        assert c.post(srv.url + DEVICE_PATH + "/poll", content=b"{}", headers={"authorization": "Bearer x"}).status_code == 401
        assert srv.mcp.devices.store.revoke("laptop") == 1
        assert signed_post(c, srv, device, DEVICE_PATH + "/poll")[0].status_code == 401


def test_relay_runs_commands_and_files_and_audits_them(tmp_path, capfd):
    with Running(build(tmp_path)) as srv:
        async def before(s):
            return {t.name for t in (await s.list_tools()).tools}
        assert not connect(srv.url, Browser(), Memory(), before) & TOOLS  # nothing enrolled: no device tools
        device = enrolled(srv, tmp_path)

        async def session(s):
            names = {t.name for t in (await s.list_tools()).tools}
            for _ in range(100):
                status = text(await s.call_tool("laptop_status", {}))
                if status["devices"][0]["attached"]:
                    break
                await asyncio.sleep(0.1)
            out = {"names": names, "status": status}
            out["echo"] = text(await s.call_tool("laptop_run_command", {"command": "echo hello; exit 3", "shell": SHELL}))
            out["write"] = text(await s.call_tool("laptop_write_file", {"path": "site/index.html", "content": "<h1>hi</h1>"}))
            out["read"] = text(await s.call_tool("laptop_read_file", {"path": "site/index.html"}))
            out["list"] = text(await s.call_tool("laptop_list_dir", {"path": "site"}))
            out["missing"] = await s.call_tool("laptop_read_file", {"path": "nope.txt"})
            out["bad"] = await s.call_tool("laptop_run_command", {"command": "echo", "timeout": 601})
            return out

        with Attached(device):
            out = connect(srv.url, Browser(), Memory(), session)
        assert TOOLS <= out["names"]
        assert out["status"]["devices"][0]["workdir"] == str(tmp_path / "work")
        echo = out["echo"]
        assert echo["exit_code"] == 3 and echo["stdout"].strip() == "hello" and echo["device"] == "laptop"
        assert out["write"]["bytes_written"] == 11 and (tmp_path / "work" / "site" / "index.html").read_text() == "<h1>hi</h1>"
        assert out["read"]["content"] == "<h1>hi</h1>"
        assert [e["name"] for e in out["list"]["entries"]] == ["index.html"]
        assert out["missing"].isError and "no such file" in out["missing"].content[0].text
        assert out["bad"].isError
        audit = {r["call"]: r for r in srv.mcp.devices.store.audit_rows()}
        rows = sorted(audit.values(), key=lambda r: r["seq"])
        assert [r["tool"] for r in rows] == ["run_command", "write_file", "read_file", "list_dir", "read_file"]
        assert [r["state"] for r in rows] == ["failed", "succeeded", "succeeded", "succeeded", "error"]
        first = rows[0]
        assert first["client_name"] == "Fixture client" and first["subject"] == "owner" and first["grant_id"]
        assert first["exit_code"] == 3 and first["stdout_sha256"] == echo["stdout_sha256"] and first["duration"] is not None
        assert first["command"] == f"[{SHELL}] echo hello; exit 3" and first["cwd"] == str(tmp_path / "work")
        assert "hello" in json.loads(first["excerpt"])["stdout"] and first["device_name"] == "laptop"
        assert "<h1>" not in (rows[1]["command"] or "") and rows[1]["stdout_bytes"] == 11  # digests, not file content
        assert "no such file" in rows[4]["detail"]
        journal = capfd.readouterr().err
        assert journal.count("aidford-device-audit") >= 10 and echo["call_id"] in journal
        log = [json.loads(line) for line in device.log_path.read_text(encoding="utf-8").splitlines()]
        assert any(e.get("call") == echo["call_id"] and e.get("exit_code") == 3 for e in log)


def test_tools_are_for_the_owner_only(tmp_path, monkeypatch):
    with Running(build(tmp_path)) as srv:
        enrolled(srv, tmp_path)
        load = oauth.OwnerOAuthProvider._load_access

        def guest(self, token):
            found = load(self, token)
            return found.model_copy(update={"subject": "guest"}) if found else None
        monkeypatch.setattr(oauth.OwnerOAuthProvider, "_load_access", guest)

        async def session(s):
            names = {t.name for t in (await s.list_tools()).tools}
            return names, await s.call_tool("laptop_status", {}), await s.call_tool("laptop_run_command", {"command": "echo"})
        names, status, run = connect(srv.url, Browser(), Memory(), session)
        assert not names & TOOLS
        assert status.isError and run.isError and "owner" in run.content[0].text
        [refused] = srv.mcp.devices.store.audit_rows()  # the attempt is on record; nothing reached the device
        assert refused["state"] == "refused" and refused["subject"] == "guest" and refused["client_name"] == "Fixture client"


def test_read_during_command_kill_switch_and_detach(tmp_path):
    with Running(build(tmp_path)) as srv:
        device = enrolled(srv, tmp_path)

        async def session(s):
            for _ in range(100):
                if text(await s.call_tool("laptop_status", {}))["devices"][0]["attached"]:
                    break
                await asyncio.sleep(0.1)
            slow = asyncio.create_task(s.call_tool("laptop_run_command", {"command": SLEEP, "shell": SHELL, "timeout": 60}))
            await asyncio.sleep(2)
            busy = await s.call_tool("laptop_list_dir", {})
            assert not slow.done()
            device.flag.write_text("off")  # the owner's kill switch on the laptop
            killed = await slow
            await asyncio.sleep(device_relay.ATTACH_GRACE + 1.5)
            detached = await s.call_tool("laptop_list_dir", {})
            return busy, killed, detached, text(await s.call_tool("laptop_status", {}))

        with Attached(device):
            busy, killed, detached, status = connect(srv.url, Browser(), Memory(), session)
        assert not busy.isError
        assert text(killed)["killed"] and text(killed)["exit_code"] is None
        assert detached.isError and "not attached" in detached.content[0].text
        assert status["devices"][0]["attached"] is False
        rows = srv.mcp.devices.store.audit_rows()
        assert [r["state"] for r in rows] == ["refused", "succeeded", "killed"]
        assert "not attached" in rows[0]["detail"]


def test_undelivered_call_is_reported_and_audited(tmp_path, monkeypatch):
    monkeypatch.setattr(device_relay, "DELIVERY_TIMEOUT", 0.5)
    monkeypatch.setattr(device_relay, "ATTACH_GRACE", 30.0)
    with Running(build(tmp_path)) as srv, httpx.Client(trust_env=False) as c:
        device = enrolled(srv, tmp_path)
        assert signed_post(c, srv, device, DEVICE_PATH + "/poll")[0].status_code == 204  # seen, then silent

        async def session(s):
            return await s.call_tool("laptop_run_command", {"command": "echo never", "shell": SHELL})
        result = connect(srv.url, Browser(), Memory(), session)
        assert result.isError and "did not pick up" in result.content[0].text
        row = srv.mcp.devices.store.audit_rows()[0]
        assert row["state"] == "undelivered" and row["finished"]
        late, _, _ = signed_post(c, srv, device, DEVICE_PATH + "/result", {"call_id": row["call"], "result": {"exit_code": 0}})
        assert late.status_code == 409


def test_admin_commands(tmp_path, capsys):
    with Running(build(tmp_path)) as srv:
        enrolled(srv, tmp_path)
    assert device_relay.admin(tmp_path / "state", "devices", None) == 0
    assert json.loads(capsys.readouterr().out)[0]["status"] == "approved"
    assert device_relay.admin(tmp_path / "state", "device-revoke", "laptop") == 0
    assert json.loads(capsys.readouterr().out) == {"revoked": 1}
    assert device_relay.admin(tmp_path / "state", "device-revoke", None) == 2
    assert device_relay.admin(tmp_path / "state", "device-audit", "5") == 0
    assert json.loads(capsys.readouterr().out) == []


def test_parallel_repos_and_queue(tmp_path):
    work=tmp_path/"work"
    for name in ("a","b"):
        subprocess.run(["git","init",str(work/name)],check=True,capture_output=True)
    (work/"log.txt").write_text("running")
    delay="Start-Sleep -Seconds 5; echo ok" if SHELL=="pwsh" else "sleep 5; echo ok"
    with Running(build(tmp_path)) as srv:
        device=enrolled(srv,tmp_path)
        async def session(s):
            for _ in range(100):
                if text(await s.call_tool("laptop_status",{}))["devices"][0]["attached"]:break
                await asyncio.sleep(.1)
            def run(name):
                return asyncio.create_task(s.call_tool("laptop_run_command",
                    {"command":delay,"cwd":str(work/name),"shell":SHELL,"parallel":True,"timeout":30}))
            first,second=run("a"),run("b")
            for _ in range(80):
                state=text(await s.call_tool("laptop_status",{}))["devices"][0]
                if state["running"]==2:break
                await asyncio.sleep(.1)
            assert state["running"]==2 and state["capacity"]==3
            third=run("a")
            read=await s.call_tool("laptop_read_file",{"path":"log.txt"})
            assert text(read)["content"]=="running"
            assert not first.done() and not second.done()
            state=text(await s.call_tool("laptop_status",{}))["devices"][0]
            assert state["queued"]==1
            return [text(x) for x in await asyncio.gather(first,second,third)]
        with Attached(device):
            results=connect(srv.url,Browser(),Memory(),session)
        assert all(r["exit_code"]==0 for r in results)
        assert len({r["call_id"] for r in results})==3
        assert all(r["state"]=="succeeded" for r in srv.mcp.devices.store.audit_rows())


def test_legacy_device_queue_and_revocation(tmp_path,monkeypatch):
    # Exercise the scheduler without the upgraded client.
    monkeypatch.setattr(device_relay,"QUEUE_WAIT",5)
    with Running(build(tmp_path)) as srv, httpx.Client(trust_env=False) as c:
        device=enrolled(srv,tmp_path)
        signed_post(c,srv,device,DEVICE_PATH+"/poll")
        async def session(s):
            first=asyncio.create_task(s.call_tool("laptop_run_command",{"command":"echo first","shell":SHELL}))
            await asyncio.sleep(.15)
            second=asyncio.create_task(s.call_tool("laptop_list_dir",{}))
            await asyncio.sleep(.15)
            st=text(await s.call_tool("laptop_status",{}))["devices"][0]
            assert st["capacity"]==1 and st["queued"]>=1
            def poll():
                return signed_post(c,srv,device,DEVICE_PATH+"/poll")[0]
            r=await asyncio.to_thread(poll)
            call=r.json()["call"]
            assert call["tool"]=="run_command"
            await asyncio.to_thread(signed_post,c,srv,device,DEVICE_PATH+"/result",{"call_id":call["id"],"result":{"exit_code":0}})
            assert text(await first)["exit_code"]==0
            # Revoked authorization must not be dispatched from an existing queue.
            srv.mcp.devices.grant_valid=lambda grant:False
            await asyncio.to_thread(poll)
            out=await second
            assert out.isError and "revoked" in out.content[0].text
        connect(srv.url,Browser(),Memory(),session)
        assert sorted(r["state"] for r in srv.mcp.devices.store.audit_rows())==["cancelled","succeeded"]
