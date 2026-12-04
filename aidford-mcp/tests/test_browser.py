import os, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import pytest
from aidford_mcp.browser import Browser, url
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200);self.send_header("Content-Type","text/html");self.end_headers()
        self.wfile.write(b'<html><title>Browser fixture</title><body><label>Name <input id="name"></label><button onclick="document.getElementById(\'result\').textContent=document.getElementById(\'name\').value">Apply</button><p id="result">Empty</p></body></html>')
def test_urls():
    for bad in ("file:///secret","javascript:alert(1)","https://user:pass@example.org"):
        with pytest.raises(ValueError):url(bad)
def test_real_browser(tmp_path):
    pytest.importorskip("playwright")
    srv=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    t=threading.Thread(target=srv.serve_forever,daemon=True);t.start()
    b=Browser(tmp_path);sid=None
    try:
        sid=b.create()["session_id"]
        r=b.batch(sid,[{"op":"open","url":f"http://127.0.0.1:{srv.server_port}"},{"op":"fill","selector":"#name","value":"Aidford"},{"op":"click","role":"button","name":"Apply"},{"op":"text","selector":"#result"},{"op":"snapshot"}])
        assert r["status"]=="ok",r
        assert r["results"][3]["result"]["text"]=="Aidford"
        assert "Aidford" in r["results"][4]["result"]["tree"]
        assert b.screenshot(sid).startswith(b"\x89PNG")
        assert b.batch(sid,[{"op":"new_tab"},{"op":"tabs"}])["status"]=="ok"
        assert b.batch(sid,[{"op":"invalid"},{"op":"click","selector":"button"}])["failed_index"]==0
        with pytest.raises(ValueError):b.artifact(b.directory(sid),"../secret")
        assert b.close(sid)["status"]=="closed";sid2=sid;sid=None
        assert b.resume(sid2)["status"]=="ready";sid=sid2
    finally:
        if sid:
            try:b.close(sid)
            except Exception:pass
        srv.shutdown();srv.server_close()

def test_owner_never_launches_or_closes_chrome(tmp_path, monkeypatch):
    b=Browser(tmp_path)
    sid="a"*32
    p=b.root/sid;p.mkdir();(p/"owner-attach").touch()
    def unavailable(*args):raise RuntimeError("not approved")
    monkeypatch.setattr(b,"connect",unavailable)
    monkeypatch.setattr(b,"launch",lambda *a:pytest.fail("must not launch owner Chrome"))
    with pytest.raises(RuntimeError):b.resume(sid)
    assert b.close(sid)=={"status":"detached","owner_browser_untouched":True}