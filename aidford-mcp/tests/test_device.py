"""The device side of MCP-113: what runs on the laptop and its rails. Needs no Core and no server."""
import base64
import os
import threading
import time

import pytest
from aidford_mcp import device as dev
from aidford_mcp.device import Capture, Device, Executor

SHELL = "pwsh" if os.name == "nt" else "bash"
SLEEP = "Start-Sleep 30" if SHELL == "pwsh" else "sleep 30"
NATIVE_EXIT_5 = "cmd /c exit 5" if SHELL == "pwsh" else "sh -c 'exit 5'"
BIG_OUTPUT = "'x' * 200000" if SHELL == "pwsh" else "head -c 200000 /dev/zero | tr '\\0' x"


@pytest.fixture
def ex(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    return Executor(tmp_path / "home", work)


def run(ex, command, **args):
    return ex.handle({"tool": "run_command", "args": {"command": command, "shell": SHELL, "timeout": 60, **args}})


def test_capture_keeps_head_and_tail():
    c = Capture(40)  # 10 bytes of head, 30 of tail
    for chunk in (b"a" * 10, b"b" * 100, b"c" * 20):
        c.feed(chunk)
    assert c.total == 130 and c.dropped == 90
    text = c.text()
    assert text.startswith("a" * 10) and text.endswith("b" * 10 + "c" * 20) and "[... 90 bytes omitted ...]" in text
    small = Capture(40)
    small.feed(b"hello")
    assert small.text() == "hello" and not small.dropped


def test_command_output_exit_code_and_cwd(ex):
    r = run(ex, "echo hi; exit 3")
    assert r["exit_code"] == 3 and r["stdout"].strip() == "hi" and not r["timed_out"] and r["shell"] in ("pwsh", "powershell", "bash")
    assert r["cwd"] == str(ex.workdir) and r["stdout_bytes"] >= 2 and len(r["stdout_sha256"]) == 64
    assert run(ex, NATIVE_EXIT_5)["exit_code"] == 5
    (ex.workdir / "sub dir").mkdir()
    here = run(ex, "pwd" if SHELL == "bash" else "(Get-Location).Path", cwd="sub dir")
    assert here["exit_code"] == 0 and "sub dir" in here["stdout"] and here["cwd"].endswith("sub dir")
    missing = run(ex, "echo x", cwd="nowhere")
    assert "error" in missing and "no such folder" in missing["error"]


def test_output_is_capped(ex):
    r = run(ex, BIG_OUTPUT)
    assert r["exit_code"] == 0 and r["stdout_bytes"] >= 200000 and r["stdout_truncated"]
    assert len(r["stdout"]) < dev.OUTPUT_CAP + 100 and "bytes omitted" in r["stdout"]


def test_timeout_kills_the_command(ex):
    started = time.monotonic()
    r = run(ex, SLEEP, timeout=2)
    assert r["timed_out"] and r["exit_code"] is None and time.monotonic() - started < 20


def test_kill_switch_refuses_and_kills(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    device = Device(tmp_path / "home")
    ex = Executor(device.home, work, device.disabled)
    out = {}
    worker = threading.Thread(target=lambda: out.setdefault("r", run(ex, SLEEP)))
    worker.start()
    time.sleep(1.5)
    device.home.mkdir(parents=True, exist_ok=True)
    device.flag.write_text("off")
    worker.join(20)
    assert out["r"]["killed"] and out["r"]["exit_code"] is None and "kill switch" in out["r"]["note"]
    refused = run(ex, "echo never")
    assert "disabled on the device" in refused["error"]


def test_files_round_trip(ex):
    w = ex.handle({"tool": "write_file", "args": {"path": "a/b.txt", "content": "héllo\n"}})
    assert w["bytes_written"] == len("héllo\n".encode()) and w["path"] == str(ex.workdir / "a" / "b.txt")
    assert "error" in ex.handle({"tool": "write_file", "args": {"path": "a/b.txt", "content": "x", "mode": "create"}})
    ex.handle({"tool": "write_file", "args": {"path": "a/b.txt", "content": "more", "mode": "append"}})
    r = ex.handle({"tool": "read_file", "args": {"path": "a/b.txt"}})
    assert r["content"] == "héllo\nmore" and r["encoding"] == "utf-8" and not r["more"]
    part = ex.handle({"tool": "read_file", "args": {"path": "a/b.txt", "max_bytes": 2}})
    assert part["content"] == "h" and part["next_offset"] == 1 and part["more"]  # never splits a character
    blob = bytes(range(256))
    ex.handle({"tool": "write_file", "args": {"path": "bin.dat", "content": base64.b64encode(blob).decode(), "encoding": "base64"}})
    r = ex.handle({"tool": "read_file", "args": {"path": "bin.dat"}})
    assert r["encoding"] == "base64" and base64.b64decode(r["content"]) == blob
    listing = ex.handle({"tool": "list_dir", "args": {}})
    assert [e["name"] for e in listing["entries"]] == ["a", "bin.dat"] and listing["entries"][0]["type"] == "dir"
    assert listing["entries"][1]["size"] == 256 and not listing["truncated"]
    assert ex.handle({"tool": "list_dir", "args": {"limit": 1}})["truncated"]


def test_device_folder_is_off_limits(tmp_path, ex):
    ex.home.mkdir(parents=True, exist_ok=True)
    (ex.home / "device-key.pem").write_text("key")
    for call in ({"tool": "read_file", "args": {"path": str(ex.home / "device-key.pem")}},
                 {"tool": "write_file", "args": {"path": str(ex.home / "disabled"), "content": ""}},
                 {"tool": "list_dir", "args": {"path": str(ex.home)}},
                 {"tool": "read_file", "args": {"path": "../home/device-key.pem"}},
                 {"tool": "run_command", "args": {"command": "echo x", "cwd": str(ex.home)}}):
        r = ex.handle(call)
        assert "off limits" in r.get("error", ""), call


def test_invalid_calls_are_refused(ex):
    for call in ({"tool": "run_command", "args": {"command": "echo", "shell": "cmd"}},
                 {"tool": "run_command", "args": {"command": "echo", "timeout": 0}},
                 {"tool": "run_command", "args": {"command": "echo", "timeout": dev.MAX_TIMEOUT + 1}},
                 {"tool": "run_command", "args": {"command": "x" * (dev.MAX_COMMAND + 1)}},
                 {"tool": "run_command", "args": {"command": "echo", "extra": 1}},
                 {"tool": "read_file", "args": {"path": "f", "max_bytes": dev.MAX_READ + 1}},
                 {"tool": "write_file", "args": {"path": "f", "content": "x" * (dev.MAX_WRITE + 1)}},
                 {"tool": "write_file", "args": {"path": "f", "content": "x", "mode": "truncate"}},
                 {"tool": "format_disk", "args": {}}, {"tool": "list_dir", "args": None}):
        assert "error" in ex.handle(call), call


def test_server_origin_and_launch():
    assert dev.server_origin("https://mcp.example.invalid/") == "https://mcp.example.invalid"
    assert dev.server_origin("http://127.0.0.1:8000") == "http://127.0.0.1:8000"
    for bad in ("http://mcp.example.invalid", "https://mcp.example.invalid/mcp", "ftp://x", ""):
        with pytest.raises(ValueError):
            dev.server_origin(bad)
    args = dev.launch_args(Device("somewhere"))
    assert args[0] == dev.background_python() and args[1:3] == ["-m", "aidford_mcp.device"] and args[-1] == "run"


@pytest.mark.skipif(os.name != "nt", reason="the logon autostart is for Windows")
def test_autostart_is_windowless_and_per_user(tmp_path, monkeypatch):
    import sys
    import types
    values = {}

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False
    fake = types.SimpleNamespace(HKEY_CURRENT_USER="HKCU", KEY_SET_VALUE=2, KEY_QUERY_VALUE=1, REG_SZ=1,
                                 OpenKey=lambda root, path, reserved, access: values.setdefault("opened", (root, path)) and Key(),
                                 SetValueEx=lambda key, name, reserved, kind, value: values.__setitem__(name, value),
                                 QueryValueEx=lambda key, name: (values[name], 1) if name in values else (_ for _ in ()).throw(FileNotFoundError()),
                                 DeleteValue=lambda key, name: values.pop(name) if name in values else (_ for _ in ()).throw(FileNotFoundError()))
    monkeypatch.setitem(sys.modules, "winreg", fake)
    device = Device(tmp_path / "home")
    command = dev.autostart(device, "install")
    assert values["opened"] == ("HKCU", dev.RUN_KEY) and values[dev.RUN_VALUE] == command
    assert "pythonw.exe" in command.lower() and "-m aidford_mcp.device" in command and command.endswith(" run")
    assert dev.autostart(device, "show") == command
    assert dev.autostart(device, "remove") is True and dev.autostart(device, "remove") is False
    assert dev.autostart(device, "show") is None


def test_single_instance(tmp_path):
    device = Device(tmp_path / "home")
    assert dev.running_pid(device) is None
    with dev.single_instance(device) as first:
        assert first
        with dev.single_instance(device) as second:
            assert not second
        assert dev.running_pid(device) == os.getpid()
    assert dev.running_pid(device) is None
