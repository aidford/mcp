"""MCP-121: original file access uses the existing Core capability and exact bytes."""
import base64
import hashlib
import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from aidford_core.memory import Conflict
from aidford_core.spaces import Principal

from aidford_mcp import file_access as files
from aidford_mcp.canonical import P, VAULT
from test_vault import authority, home_space, RemoteLike


@pytest.fixture
def world(tmp_path):
    r, me, home = home_space(tmp_path)
    a, _ = authority(tmp_path, r, me, {"Alpha": {"space": home.id, "path": P + "Alpha"}})
    return a, r, me, home


def test_local_byte_roundtrip_and_cas(world):
    a, r, me, home = world
    path = "Life/MyCar.txt"
    data = b'{"events":[]}\n'
    b64 = base64.b64encode(data).decode()
    made = files.write(a, VAULT, path, b64, "create")
    assert made == {"path": path, "bytes": len(data), "version": hashlib.sha256(data).hexdigest()}
    assert files.read(a, VAULT, path) == made
    assert files.read(a, VAULT, path, include_text=True)["text"] == data.decode()
    with pytest.raises(ValueError, match="choose"):
        files.read(a, VAULT, path, True, True)
    assert base64.b64decode(files.read(a, VAULT, path, True)["data_b64"]) == data
    assert files.search(a, VAULT, "mycar") == [{"path": path, "kind": "asset"}]
    with pytest.raises(Conflict):
        files.write(a, VAULT, path, b64, "create")
    with pytest.raises(Conflict):
        files.write(a, VAULT, path, b64, "replace", "0" * 64)
    with pytest.raises(ValueError):
        files.write(a, VAULT, path, b64, "replace")
    changed = files.write(a, VAULT, path, "e30=", "replace", made["version"])
    assert changed["version"] != made["version"]
    assert files.read(a, VAULT, path, True)["data_b64"] == "e30="


def test_paths_projects_and_reader(world):
    a, r, me, home = world
    path = P + "Alpha/Files/report.txt"
    files.write(a, "Alpha", path, "e30=", "create")
    assert files.search(a, VAULT, "report") == []
    assert files.search(a, "Alpha", "report") == [{"path": path, "kind": "asset"}]
    for bad in ("../outside.txt", ".hidden/file.txt", "System/file.txt", "Life/Ключи/backup.txt",
                "Life/Ключница.txt", "Life/credentials.json", path, "Life/data.md", "Life/Board.base"):
        with pytest.raises((ValueError, PermissionError)):
            files.read(a, VAULT, bad)
    with pytest.raises(PermissionError):
        files.write(a, "Alpha", P + "Alpha/Задачи/file.txt", "e30=", "create")
    with pytest.raises(PermissionError):
        files.read(a, "Alpha", "Life/file.txt")
    reader = Principal(subject="reader")
    r.grant(me, home.id, reader.subject, ["read"], home.revision)
    a.p = reader
    assert files.read(a, "Alpha", path)["bytes"] == 2
    with pytest.raises(PermissionError):
        files.write(a, "Alpha", path, "e30=", "replace", hashlib.sha256(b"{}").hexdigest())


def test_remote_contract_and_integrity(world, monkeypatch):
    a, r, _, home = world
    a.r = RemoteLike(r, "http://localhost:9999/v1/spaces")
    path = "Life/MyCar-backup.json"
    data = b'{"CarsData":[{"events":[]}]}'
    sha = hashlib.sha256(data).hexdigest()
    encoded = base64.b64encode(data).decode()
    seen = []
    state = {"error": None, "corrupt": False}

    class Response:
        def __init__(self, body):
            self.body = body
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, n): return json.dumps(self.body).encode()[:n]

    def open_request(req, timeout):
        body = json.loads(req.data)
        seen.append((req.full_url, body))
        assert req.get_header("Authorization") == "Bearer memory-key"
        if state["error"]:
            raise HTTPError(req.full_url, state["error"], "fixture", None, None)
        if body["operation"] == "search":
            return Response({"results": [{"path": path, "kind": "asset"},
                            {"path": "Life/Ключи/secret.json", "kind": "asset"},
                            {"path": "Life/note.md", "kind": "note"}]})
        result = {"path": path, "bytes": len(data), "version": "0"*64 if state["corrupt"] else sha}
        if body["operation"] == "asset":
            result["data_b64"] = encoded
        else:
            assert body["data_b64"] == encoded
        return Response(result)

    monkeypatch.setattr("urllib.request.build_opener", lambda *args: SimpleNamespace(open=open_request))
    assert files.search(a, VAULT, "backup") == [{"path": path, "kind": "asset"}]
    assert files.read(a, VAULT, path, True)["data_b64"] == encoded
    assert files.write(a, VAULT, path, encoded, "replace", sha)["version"] == sha
    assert seen[-1] == ("http://localhost:9999/v1/vault",
                        {"operation": "write_asset", "space_id": home.id, "path": path,
                         "mode": "replace", "expected": sha, "data_b64": encoded})
    state["corrupt"] = True
    with pytest.raises(ValueError, match="integrity mismatch"):
        files.read(a, VAULT, path)
    with pytest.raises(ValueError, match="unconfirmed"):
        files.write(a, VAULT, path, encoded, "create")
    for status, err in ((403, PermissionError), (409, Conflict), (404, FileNotFoundError), (422, ValueError)):
        state["error"] = status
        with pytest.raises(err):
            files.write(a, VAULT, path, encoded, "create")


def test_limits_and_guard_before_transport(world, monkeypatch):
    a, _, _, _ = world
    def forbidden(*args):
        pytest.fail("invalid data reached Core")
    monkeypatch.setattr(files, "call", forbidden)
    with pytest.raises(ValueError):
        files.write(a, VAULT, "Life/file.txt", "!", "create")
    with pytest.raises(ValueError):
        files.write(a, VAULT, "Life/file.txt", base64.b64encode(b"x"*(files.FILE_LIMIT+1)).decode(), "create")
    with pytest.raises(PermissionError):
        files.write(a, VAULT, "Life/file.txt", base64.b64encode(b"password: test-only").decode(), "create")

def test_tool_wires_existing_authority_and_requires_trust(world):
    from aidford_mcp import canonical_tools
    a, _, _, _ = world
    tools = {}
    class Registry:
        def tool(self):
            def register(fn):
                tools[fn.__name__] = fn
                return fn
            return register
    g = SimpleNamespace(authority=a, trusted=True)
    canonical_tools.register(Registry(), g, execution=False)
    memory = tools["aidford_memory"]
    path = "Life/sample.txt"
    created = memory(VAULT, "asset_write", path=path, mode="create", data_b64="e30=")
    read = memory(VAULT, "asset_read", path=path, include_text=True)
    assert read["result"]["text"] == "{}"
    assert created["result"]["version"] == read["result"]["version"]
    g.trusted = False
    with pytest.raises(PermissionError):
        memory(VAULT, "asset_read", path=path, include_data=True)
    with pytest.raises(PermissionError):
        memory(VAULT, "asset_write", path=path, mode="create", data_b64="e30=")
