"""This computer as an attached device of the owner's remote MCP (MCP-113).

`aidford-mcp device run` keeps an outbound HTTPS long-poll to the remote MCP
and executes the calls that the owner's own connectors send through it: run a
command (PowerShell 7 by default, or Git Bash), read or write a file, list a
folder. No inbound port is opened; the server side is device_relay.py.

Rails that live here, so the server cannot override them:

- the kill switch: `device disable` writes a flag file; the device then stops
  polling, refuses calls and kills a running command within a second.
  `device stop` ends the process;
- a bounded pool, repository-scoped mutation locks, a timeout per command (default 120 s, at most 600 s)
  that kills the whole process tree, and 64 KiB kept per output stream;
- the file tools never touch this device's own folder (its key and switch).

Commands run as the owner's user: this is a deliberate remote shell for the
owner, not a sandbox. Needs httpx and PyJWT with cryptography, not Core.
"""
from __future__ import annotations
import argparse
import base64
import hashlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .process import background_process_options, background_python

# Protocol shared with device_relay.py.
DEVICE_PATH = "/device"
SCHEME = "AidfordDevice"
TOKEN_TTL = 60
DEVICE_CAPACITY = 3
DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
MAX_COMMAND = 8000  # characters; PowerShell's encoded command must fit a Windows command line
MAX_PATH = 1024
OUTPUT_CAP = 64 * 1024  # bytes kept per stream: the first quarter and the last three quarters
DEFAULT_READ = 64 * 1024
MAX_READ = 256 * 1024
MAX_WRITE = 1024 * 1024
DEFAULT_LIST = 200
MAX_LIST = 1000
SHELLS = ("pwsh", "bash")
WRITE_MODES = ("overwrite", "create", "append")

POLL_TIMEOUT = 60  # the server answers a poll within 25 s
LOG_LIMIT = 2 * 1024 * 1024
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "AidfordMCPDevice"
# Applied to every command: UTF-8 output and no progress records on stderr.
PWSH_PREFIX = ("$ProgressPreference='SilentlyContinue';"
               "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
               "$OutputEncoding=[Console]::OutputEncoding\n")
# pwsh -Command reports 1 for a failing native command; pass its own exit code instead.
PWSH_SUFFIX = "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 } }"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def fingerprint(public_key: bytes) -> str:
    """Short key fingerprint that the device prints and the approval page shows."""
    h = hashlib.sha256(public_key).hexdigest()[:16]
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


def server_origin(value: str) -> str:
    u = urlsplit((value or "").strip().rstrip("/"))
    local = u.scheme == "http" and u.hostname in {"127.0.0.1", "localhost", "::1"}
    if (u.scheme != "https" and not local) or not u.hostname or u.path or u.query or u.fragment or u.username:
        raise ValueError("--server must be the https origin of the remote MCP, without a path")
    return f"{u.scheme}://{u.netloc}"


def default_home() -> Path:
    if os.environ.get("AIDFORD_DEVICE_HOME"):
        return Path(os.environ["AIDFORD_DEVICE_HOME"])
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "AidfordMCP" / "device"
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "aidford-mcp" / "device"


def _redact(text: str) -> str:
    from .privacy import SECRET
    return SECRET.sub("[REDACTED]", text)


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("aidford-mcp")
    except Exception:
        return "unknown"


def _say(text: str) -> None:
    if sys.stdout is not None:  # pythonw has no console
        print(text, flush=True)


class Device:
    """Files of this device: config, key, kill switch, local log and the single-instance lock."""

    def __init__(self, home=None):
        self.home = Path(home) if home else default_home()
        self.config_path = self.home / "device.json"
        self.key_path = self.home / "device-key.pem"
        self.flag = self.home / "disabled"
        self.log_path = self.home / "device.log"
        self.lock_path = self.home / "device.lock"
        self.pid_path = self.home / "device.pid"
        self._key = None
        self._log_lock = threading.Lock()

    def config(self) -> dict:
        try:
            return json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save(self, config: dict) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(config, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)

    @property
    def server(self) -> str:
        return self.config()["server"]

    @property
    def device_id(self) -> str:
        return self.config()["device_id"]

    def enrolled(self) -> bool:
        c = self.config()
        return bool(c.get("device_id")) and not c.get("pending") and self.key_path.is_file()

    def disabled(self) -> bool:
        return self.flag.exists()

    def workdir(self) -> Path:
        configured = os.environ.get("AIDFORD_DEVICE_WORKDIR") or self.config().get("workdir")
        if configured:
            return Path(configured)
        if os.name == "nt" and Path("C:/work").is_dir():
            return Path("C:/work")
        return Path.home()

    def new_key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        key = Ed25519PrivateKey.generate()
        self.home.mkdir(parents=True, exist_ok=True)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        tmp = self.key_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        os.replace(tmp, self.key_path)
        self._key = key
        return key

    def key(self):
        if self._key is None:
            from cryptography.hazmat.primitives import serialization
            self._key = serialization.load_pem_private_key(self.key_path.read_bytes(), password=None)
        return self._key

    def public_key(self) -> bytes:
        from cryptography.hazmat.primitives import serialization
        return self.key().public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)

    def sign(self, path: str, body: bytes, device_id=None, server=None) -> str:
        """Short-lived EdDSA token bound to this path, this body and a one-time ID."""
        import jwt
        config = self.config()
        device_id = device_id or config["device_id"]
        now = int(time.time())
        claims = {"iss": device_id, "aud": (server or config["server"]) + DEVICE_PATH, "iat": now, "exp": now + TOKEN_TTL,
                  "jti": secrets.token_urlsafe(18), "htm": "POST", "htu": path, "bh": hashlib.sha256(body).hexdigest()}
        return jwt.encode(claims, self.key(), algorithm="EdDSA", headers={"kid": device_id})

    def post(self, http, path: str, payload: dict, device_id=None, server=None):
        body = json.dumps(payload).encode()  # ASCII escapes survive odd Windows file names (lone surrogates)
        server = server or self.server
        return http.post(server + path, content=body, headers={
            "authorization": f"{SCHEME} {self.sign(path, body, device_id, server)}", "content-type": "application/json"})

    def record(self, call: dict, result: dict) -> None:
        """Local log of what ran here, next to the server's audit."""
        args = call.get("args") or {}
        entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "call": call.get("id"),
                 "tool": call.get("tool"), "cwd": result.get("cwd") or result.get("path") or args.get("path"),
                 "command": _redact(str(args.get("command", "")))[:500] or None,
                 "exit_code": result.get("exit_code"), "error": result.get("error"), "duration": result.get("duration")}
        self.log(entry)

    def log(self, entry) -> None:
        with self._log_lock:self._log(entry)

    def _log(self, entry) -> None:
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            if self.log_path.exists() and self.log_path.stat().st_size > LOG_LIMIT:
                os.replace(self.log_path, self.log_path.with_suffix(".log.1"))
            if isinstance(entry, str):
                entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": entry}
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass


# --- execution ----------------------------------------------------------------------------


class Capture:
    """Bounded output: keeps the first quarter and the last three quarters, hashes and counts everything."""

    def __init__(self, limit=OUTPUT_CAP):
        self.head_limit = limit // 4
        self.tail_limit = limit - self.head_limit
        self.head, self.tail = bytearray(), bytearray()
        self.total = 0
        self.sha = hashlib.sha256()

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        self.sha.update(chunk)
        if len(self.head) < self.head_limit:
            take = self.head_limit - len(self.head)
            self.head += chunk[:take]
            chunk = chunk[take:]
        if chunk:
            self.tail += chunk
            if len(self.tail) > self.tail_limit:
                del self.tail[:len(self.tail) - self.tail_limit]

    @property
    def dropped(self) -> int:
        return self.total - len(self.head) - len(self.tail)

    def text(self) -> str:
        head = self.head.decode("utf-8", errors="replace")
        tail = self.tail.decode("utf-8", errors="replace")
        if not self.dropped:
            return (self.head + self.tail).decode("utf-8", errors="replace")
        return f"{head}\n[... {self.dropped} bytes omitted ...]\n{tail}"


def _pump(stream, capture: Capture) -> None:
    try:
        while True:
            chunk = stream.read1(65536)
            if not chunk:
                break
            capture.feed(chunk)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def kill_tree(process) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=15, **background_process_options())
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()


def find_pwsh():
    for name in ("pwsh", "powershell"):
        exe = shutil.which(name)
        if exe:
            return exe, name
    raise FileNotFoundError("PowerShell is not installed on this device")


def find_bash() -> str:
    override = os.environ.get("AIDFORD_DEVICE_BASH")
    if override:
        return override
    if os.name != "nt":
        return shutil.which("bash") or "/bin/bash"
    # Git Bash, not the WSL launcher that may come first on PATH.
    candidates = []
    git = shutil.which("git")
    if git:
        for parent in list(Path(git).resolve().parents)[:3]:
            candidates.append(parent / "bin" / "bash.exe")
    candidates.append(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git" / "bin" / "bash.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError("Git Bash not found; set AIDFORD_DEVICE_BASH")


def available_shells() -> list[str]:
    shells = []
    for name, find in (("pwsh", find_pwsh), ("bash", find_bash)):
        try:
            find()
            shells.append(name)
        except FileNotFoundError:
            pass
    return shells


def _inside(path: Path, root: Path) -> bool:
    p, r = os.path.normcase(str(path)), os.path.normcase(str(root))
    return p == r or p.startswith(r.rstrip("\\/") + os.sep)


def _text(value, name, limit=MAX_PATH, empty=False) -> str:
    if not isinstance(value, str) or "\x00" in value or len(value) > limit or (not empty and not value.strip()):
        raise ValueError(f"{name}: a string of at most {limit} characters")
    return value


class Executor:
    """Runs one call; never raises: errors come back as {"error": ...}."""

    def __init__(self, home: Path, workdir: Path, disabled=lambda: False, output_cap=OUTPUT_CAP):
        self.home = Path(home).resolve()
        self.workdir = Path(workdir)
        self.disabled = disabled
        self.output_cap = output_cap
        self._condition = threading.Condition()
        self._repositories = set()
        self._exclusive = False
        self._exclusive_waiters = 0

    def handle(self, call: dict) -> dict:
        tool, args = call.get("tool"), call.get("args")
        if self.disabled():
            return {"error": "disabled on the device by the owner; nothing ran"}
        handlers = {"run_command": self.run_command, "read_file": self.read_file, "write_file": self.write_file,
                    "list_dir": self.list_dir}
        if tool not in handlers or not isinstance(args, dict):
            return {"error": f"unknown call {tool!r}"}
        try:
            args=dict(args)
            if tool in ("read_file","list_dir"):return handlers[tool](**args)
            parallel=args.pop("parallel",False) if tool=="run_command" else False
            duration=args.get("timeout",DEFAULT_TIMEOUT) if tool=="run_command" else 60
            if type(duration) is not int or not 1<=duration<=MAX_TIMEOUT:
                raise ValueError("invalid timeout")
            deadline=time.monotonic()+duration
            if parallel is True:
                cwd=self.resolve(args.get("cwd")).resolve()
                if not args.get("cwd") or not cwd.is_dir():raise ValueError("parallel requires a Git repository cwd")
                git=subprocess.run(["git","rev-parse","--path-format=absolute","--git-common-dir"],cwd=cwd,
                    capture_output=True,text=True,timeout=min(5,duration),check=True,**background_process_options())
                repository=os.path.normcase(str((cwd / git.stdout.strip()).resolve()))
            else:repository=None
            with self._mutation(repository,deadline):
                if tool=="run_command":
                    args["timeout"]=max(1,int(deadline-time.monotonic()))
                return handlers[tool](**args)
        except TypeError as e:
            return {"error": f"invalid arguments: {e}"}
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"}

    @contextmanager
    def _mutation(self,repository,deadline):
        # A caller's declaration coordinates trusted owner shells; it is not a
        # sandbox. Resolve Git common-dir to serialize linked worktrees too.
        with self._condition:
            if repository is None:self._exclusive_waiters+=1
            try:
                while self._exclusive or (bool(self._repositories) if repository is None else
                        self._exclusive_waiters or repository in self._repositories or len(self._repositories)>=DEVICE_CAPACITY-1):
                    if self.disabled():raise PermissionError("device disabled; nothing ran")
                    remaining=deadline-time.monotonic()
                    if remaining<=0:raise TimeoutError("repository queue deadline; nothing ran")
                    self._condition.wait(min(.2,remaining))
                if self.disabled():raise PermissionError("device disabled; nothing ran")
                if time.monotonic()>=deadline:raise TimeoutError("repository queue deadline; nothing ran")
                if repository is None:self._exclusive=True
                else:self._repositories.add(repository)
            finally:
                if repository is None:self._exclusive_waiters-=1
        try:yield
        finally:
            with self._condition:
                if repository is None:self._exclusive=False
                else:self._repositories.remove(repository)
                self._condition.notify_all()

    def resolve(self, path) -> Path:
        if path is None or path == "":
            p = self.workdir
        else:
            p = Path(os.path.expanduser(_text(path, "path")))
            if not p.is_absolute():
                p = self.workdir / p
        p = Path(os.path.abspath(p))
        if _inside(p.resolve(), self.home) or _inside(p, self.home):
            raise PermissionError("this device's own folder (key and kill switch) is off limits to remote calls")
        return p

    def run_command(self, command, cwd=None, shell="pwsh", timeout=DEFAULT_TIMEOUT) -> dict:
        command = _text(command, "command", MAX_COMMAND)
        if shell not in SHELLS:
            raise ValueError(f"shell: one of {', '.join(SHELLS)}")
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= MAX_TIMEOUT:
            raise ValueError(f"timeout: 1 to {MAX_TIMEOUT} seconds")
        where = self.resolve(cwd)
        if not where.is_dir():
            raise NotADirectoryError(f"no such folder: {where}")
        if shell == "pwsh":
            exe, used = find_pwsh()
            encoded = base64.b64encode((PWSH_PREFIX + command + PWSH_SUFFIX).encode("utf-16-le")).decode()
            argv = [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text", "-EncodedCommand", encoded]
        else:
            argv, used = [find_bash(), "-c", command], "bash"
        env = dict(os.environ)
        # Never wait for a credential prompt nobody can answer; keep Git Bash in cwd.
        env.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "CHERE_INVOKING": "1"})
        options = background_process_options() if os.name == "nt" else {"start_new_session": True}
        out, err = Capture(self.output_cap), Capture(self.output_cap)
        started = time.monotonic()
        process = subprocess.Popen(argv, cwd=where, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, **options)
        readers = [threading.Thread(target=_pump, args=(s, c), daemon=True) for s, c in ((process.stdout, out), (process.stderr, err))]
        for reader in readers:
            reader.start()
        ended = None
        while True:
            try:
                process.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() - started >= timeout:
                    ended = "timed_out"
                elif self.disabled():
                    ended = "killed"
                if ended:
                    kill_tree(process)
                    break
        for reader in readers:
            reader.join(5)
        result = {"exit_code": None if ended else process.returncode, "timed_out": ended == "timed_out",
                  "killed": ended == "killed", "duration": round(time.monotonic() - started, 3), "cwd": str(where),
                  "shell": used}
        for name, capture in (("stdout", out), ("stderr", err)):
            result.update({name: capture.text(), f"{name}_bytes": capture.total, f"{name}_sha256": capture.sha.hexdigest(),
                           f"{name}_truncated": capture.dropped > 0})
        if any(reader.is_alive() for reader in readers):
            result["note"] = "a background process still holds the output; it was not waited for"
        if ended == "killed":
            result["note"] = "killed by the kill switch on the device"
        return result

    def read_file(self, path, offset=0, max_bytes=DEFAULT_READ) -> dict:
        if not isinstance(offset, int) or offset < 0 or not isinstance(max_bytes, int) or not 1 <= max_bytes <= MAX_READ:
            raise ValueError(f"offset >= 0 and max_bytes 1 to {MAX_READ}")
        p = self.resolve(_text(path, "path"))
        if not p.is_file():
            raise FileNotFoundError(f"no such file: {p}")
        size = p.stat().st_size
        with p.open("rb") as f:
            f.seek(offset)
            data = f.read(max_bytes)
        text = None
        if b"\x00" not in data:
            for cut in range(4):  # a multi-byte character may straddle the end of the window
                if cut and offset + len(data) >= size:
                    break
                try:
                    text = data[:len(data) - cut].decode("utf-8")
                    data = data[:len(data) - cut]
                    break
                except UnicodeDecodeError:
                    continue
        end = offset + len(data)
        return {"path": str(p), "size": size, "offset": offset, "next_offset": end, "more": end < size,
                "bytes": len(data), "encoding": "utf-8" if text is not None else "base64",
                "content": text if text is not None else base64.b64encode(data).decode(),
                "sha256": hashlib.sha256(data).hexdigest()}

    def write_file(self, path, content, mode="overwrite", encoding="utf-8") -> dict:
        if mode not in WRITE_MODES:
            raise ValueError(f"mode: one of {', '.join(WRITE_MODES)}")
        if not isinstance(content, str):
            raise ValueError("content: a string")
        if encoding == "utf-8":
            data = content.encode("utf-8")
        elif encoding == "base64":
            data = base64.b64decode(content, validate=True)
        else:
            raise ValueError("encoding: utf-8 or base64")
        if len(data) > MAX_WRITE:
            raise ValueError(f"content: at most {MAX_WRITE} bytes")
        p = self.resolve(_text(path, "path"))
        p.parent.mkdir(parents=True, exist_ok=True)
        if mode == "create":
            with p.open("xb") as f:
                f.write(data)
        elif mode == "append":
            with p.open("ab") as f:
                f.write(data)
        else:
            tmp = p.with_name(f".{p.name}.aidford-{secrets.token_hex(4)}")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, p)
            finally:
                tmp.unlink(missing_ok=True)
        return {"path": str(p), "mode": mode, "bytes_written": len(data), "size": p.stat().st_size,
                "sha256": hashlib.sha256(data).hexdigest()}

    def list_dir(self, path=None, limit=DEFAULT_LIST) -> dict:
        if not isinstance(limit, int) or not 1 <= limit <= MAX_LIST:
            raise ValueError(f"limit: 1 to {MAX_LIST}")
        p = self.resolve(path)
        if not p.is_dir():
            raise NotADirectoryError(f"no such folder: {p}")
        rows = []
        with os.scandir(p) as it:
            for entry in it:
                try:
                    kind = "link" if entry.is_symlink() else "dir" if entry.is_dir() else "file" if entry.is_file() else "other"
                    st = entry.stat(follow_symlinks=False)
                    rows.append({"name": entry.name, "type": kind, "size": st.st_size if kind == "file" else None,
                                 "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds")})
                except OSError:
                    rows.append({"name": entry.name, "type": "unreadable"})
        rows.sort(key=lambda r: (r["type"] != "dir", r["name"].casefold()))
        return {"path": str(p), "total": len(rows), "entries": rows[:limit], "truncated": len(rows) > limit}


# --- the attached runtime -----------------------------------------------------------------


def _lock(f) -> bool:
    """Non-blocking exclusive lock, released when the file closes (also when the process dies)."""
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


@contextmanager
def single_instance(device: Device):
    """True while this process is the only running device for this folder."""
    device.home.mkdir(parents=True, exist_ok=True)
    with open(device.lock_path, "a+b") as f:
        if not _lock(f):
            yield False
            return
        device.pid_path.write_text(str(os.getpid()))
        try:
            yield True
        finally:
            device.pid_path.unlink(missing_ok=True)


def running_pid(device: Device):
    """PID of the running device process, or None."""
    if not device.lock_path.exists():
        return None
    with open(device.lock_path, "a+b") as f:
        if _lock(f):
            return None
    try:
        return int(device.pid_path.read_text())
    except (OSError, ValueError):
        return -1


def run(device: Device, stop: threading.Event | None = None, http=None) -> int:
    """Poll the server; use bounded concurrent workers only after negotiation."""
    import httpx
    if not device.enrolled():
        _say("This device is not enrolled: run 'aidford-mcp device enroll --server https://<mcp-host>' first.")
        return 2
    stop = stop or threading.Event()
    with single_instance(device) as alone:
        if not alone:
            _say("Another device process is already running for this folder.")
            return 1
        executor = Executor(device.home, device.workdir(), device.disabled)
        info = {"name": device.config().get("name"), "platform": sys.platform, "version": _version(),
                "workdir": str(executor.workdir), "shells": available_shells(),"capacity":DEVICE_CAPACITY}
        own = http is None
        http = http or httpx.Client(timeout=httpx.Timeout(POLL_TIMEOUT, connect=15))
        device.log("started")
        state = {"backoff": 1, "quiet": None}
        pool=ThreadPoolExecutor(max_workers=DEVICE_CAPACITY,thread_name_prefix="aidford-device")
        futures=set()
        try:
            while not stop.is_set():
                try:
                    futures={f for f in futures if not f.done()}
                    if len(futures)>=DEVICE_CAPACITY:
                        wait(futures,timeout=.2,return_when=FIRST_COMPLETED);continue
                    _serve_once(device, http, executor, info, stop, state,pool,futures)
                except Exception as e:  # a windowless process has nobody to show a traceback to: log and go on
                    device.log(f"error: {type(e).__name__}: {e}")
                    stop.wait(state["backoff"])
                    state["backoff"] = min(60, state["backoff"] * 2)
        finally:
            pool.shutdown(wait=True)
            if own:
                http.close()
            device.log("stopped")
    return 0


def _serve_once(device: Device, http, executor: Executor, info: dict, stop: threading.Event, state: dict, pool=None, futures=None) -> None:
    """One poll and, when a call comes, its execution and result."""
    import httpx

    def note(message):
        if state["quiet"] != message:
            device.log(message)
            state["quiet"] = message

    def back_off(seconds=None):
        stop.wait(seconds or state["backoff"])
        state["backoff"] = min(60, state["backoff"] * 2)

    if device.disabled():
        note("disabled: not polling")
        stop.wait(1)
        return
    try:
        r = device.post(http, DEVICE_PATH + "/poll", {"info": info})
    except httpx.HTTPError as e:
        note(f"server unreachable: {type(e).__name__}")
        return back_off()
    if r.status_code not in (200, 204):
        reason = {401: "rejected: the device is revoked or not enrolled", 404: "the server has no device support"}
        note(reason.get(r.status_code, f"server answered {r.status_code}"))
        return back_off(60 if r.status_code in reason else None)
    if state["quiet"]:
        device.log("attached")
        state["quiet"] = None
    state["backoff"] = 1
    if r.status_code == 204:
        return
    try:
        call = r.json()["call"]
        if not isinstance(call, dict):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        return
    def finish():
        result = executor.handle(call)
        device.record(call, result)
        deliver(device, http, call.get("id"), result, stop)
    # A legacy relay ignores advertised capacity. Keep its original serial
    # behavior until the signed-device poll endpoint acknowledges capacity.
    if pool is not None and r.headers.get("X-Aidford-Device-Capacity")=="3":
        futures.add(pool.submit(finish))
    else:finish()


def deliver(device: Device, http, call_id, result: dict, stop: threading.Event) -> bool:
    import httpx
    for delay in (0, 1, 2, 4, 8, 15, 30):
        if delay:
            stop.wait(delay)
        try:
            r = device.post(http, DEVICE_PATH + "/result", {"call_id": call_id, "result": result})
            if r.status_code < 500:
                return r.status_code == 200
        except httpx.HTTPError:
            continue
    device.log({"event": "result not delivered", "call": call_id})
    return False


def enroll(device: Device, server: str, name: str, workdir=None, open_browser=True, wait=600, poll=3.0, out=_say) -> bool:
    """Make a key, ask the server to enroll it, and wait for the owner to approve it in the browser."""
    import httpx
    server = server_origin(server)
    name = (name or "").strip()
    if not 1 <= len(name) <= 40 or not name.isprintable():
        raise ValueError("--name: 1 to 40 printable characters")
    if workdir and not Path(workdir).is_dir():
        raise ValueError(f"--workdir: no such folder: {workdir}")
    device.new_key()
    public = device.public_key()
    with httpx.Client(timeout=30) as http:
        r = http.post(server + DEVICE_PATH + "/enroll", json={"name": name, "platform": sys.platform, "public_key": b64url(public)})
        if r.status_code != 201:
            raise RuntimeError(f"enrollment refused ({r.status_code}): {r.text[:200]}")
        data = r.json()
        config = {"server": server, "device_id": data["device_id"], "name": name, "pending": True}
        if workdir:
            config["workdir"] = str(Path(workdir).resolve())
        device.save(config)
        out(f"Approve this device in your browser (sign in as the owner):\n  {data['approve_url']}\n"
            f"Type this code there: {data['user_code']}\nKey fingerprint: {fingerprint(public)}")
        if open_browser:
            import webbrowser
            webbrowser.open(data["approve_url"])
        deadline = time.monotonic() + min(wait, int(data.get("expires_in", wait)))
        while time.monotonic() < deadline:
            time.sleep(poll)
            try:
                s = device.post(http, DEVICE_PATH + "/status", {}, config["device_id"], server)
            except httpx.HTTPError:
                continue
            if s.status_code == 200 and s.json().get("status") == "approved":
                config.pop("pending")
                config["enrolled"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                device.save(config)
                device.log("enrolled")
                out(f"Enrolled as '{name}'.")
                return True
            if s.status_code == 401:
                break
    out("Not approved: the request was denied or expired. Run enroll again.")
    return False


def start(device: Device) -> int:
    """Start the device now, windowless and independent of this console."""
    pid = running_pid(device)
    if pid:
        return pid
    options = background_process_options()
    if os.name == "nt":
        options = {"creationflags": options.get("creationflags", 0) | subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        options = {"start_new_session": True}
    process = subprocess.Popen(launch_args(device), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, close_fds=True, **options)
    # A virtual environment's pythonw.exe is a launcher; report the process that holds the lock.
    for _ in range(50):
        pid = running_pid(device)
        if pid or process.poll() is not None:
            return pid or process.pid
        time.sleep(0.1)
    return process.pid


def stop_running(device: Device) -> bool:
    pid = running_pid(device)
    if not pid or pid < 0:
        return False
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15, **background_process_options())
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return False
    return True


def launch_args(device: Device) -> list[str]:
    return [background_python(), "-m", "aidford_mcp.device", "--home", str(device.home), "run"]


def autostart(device: Device, action: str):
    """Windowless start at the owner's logon (HKCU Run: the current user only, no administrator)."""
    if os.name != "nt":
        raise SystemExit("autostart is for Windows; elsewhere use your service manager with: " + " ".join(launch_args(device)))
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
        if action == "install":
            command = subprocess.list2cmdline(launch_args(device))
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, command)
            return command
        if action == "remove":
            try:
                winreg.DeleteValue(key, RUN_VALUE)
                return True
            except FileNotFoundError:
                return False
        try:
            return winreg.QueryValueEx(key, RUN_VALUE)[0]
        except FileNotFoundError:
            return None


def status(device: Device) -> dict:
    config = device.config()
    report = {"home": str(device.home), "server": config.get("server"), "name": config.get("name"),
              "device_id": config.get("device_id"), "enrolled": device.enrolled(), "pending": bool(config.get("pending")),
              "disabled": device.disabled(), "running_pid": running_pid(device), "workdir": str(device.workdir()),
              "shells": available_shells()}
    if device.key_path.is_file():
        report["fingerprint"] = fingerprint(device.public_key())
    if os.name == "nt":
        report["autostart"] = autostart(device, "show")
    return report


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="aidford-mcp device", description="This computer as an attached device of the owner's remote MCP")
    p.add_argument("--home", help="device folder (default: per-user application data)")
    sub = p.add_subparsers(dest="command", required=True)
    e = sub.add_parser("enroll", help="enroll once: the owner approves it in the browser")
    e.add_argument("--server", required=True, help="https origin of the remote MCP")
    e.add_argument("--name", default="laptop")
    e.add_argument("--workdir", help="default folder for commands and relative paths")
    e.add_argument("--no-browser", action="store_true")
    e.add_argument("--force", action="store_true", help="replace an existing enrollment")
    sub.add_parser("run", help="attach and serve calls until stopped")
    sub.add_parser("start", help="start 'run' now, windowless")
    sub.add_parser("stop", help="end the running device process")
    sub.add_parser("disable", help="kill switch: stop serving calls and kill a running command")
    sub.add_parser("enable", help="undo disable")
    sub.add_parser("status")
    sub.add_parser("forget", help="delete this device's key and configuration (revoke it on the server too)")
    a = sub.add_parser("autostart", help="windowless start at logon for this user")
    a.add_argument("action", choices=["install", "remove", "show"])
    args = p.parse_args(argv)
    device = Device(args.home)
    if args.command == "enroll":
        if device.enrolled() and not args.force:
            _say("Already enrolled; pass --force to enroll a new key.")
            return 1
        return 0 if enroll(device, args.server, args.name, args.workdir, not args.no_browser) else 1
    if args.command == "run":
        return run(device)
    if args.command == "start":
        if not device.enrolled():
            _say("Not enrolled.")
            return 2
        _say(json.dumps({"started": start(device)}))
        return 0
    if args.command == "stop":
        _say(json.dumps({"stopped": stop_running(device)}))
        return 0
    if args.command == "disable":
        device.home.mkdir(parents=True, exist_ok=True)
        device.flag.write_text("disabled by the owner " + datetime.now(timezone.utc).isoformat(timespec="seconds") + "\n")
        device.log("kill switch on")
        _say("Disabled: no call runs until 'aidford-mcp device enable'.")
        return 0
    if args.command == "enable":
        device.flag.unlink(missing_ok=True)
        device.log("kill switch off")
        _say("Enabled.")
        return 0
    if args.command == "forget":
        stop_running(device)
        for path in (device.key_path, device.config_path):
            path.unlink(missing_ok=True)
        _say("Key and configuration deleted. Revoke the device on the server as well.")
        return 0
    if args.command == "autostart":
        _say(json.dumps({args.action: autostart(device, args.action)}))
        return 0
    _say(json.dumps(status(device), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
