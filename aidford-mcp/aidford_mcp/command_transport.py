"""Execute source as a file, never as nested shell-quoted text."""
from contextlib import contextmanager
from pathlib import Path
import os
import base64
import shutil
import subprocess
import tempfile
from .process import background_python


def _win_path(path):
    if os.name == "nt":
        return str(path)
    return subprocess.check_output(["wslpath", "-w", str(path)], text=True).strip()


@contextmanager
def script_command(shell, source, runtime_dir):
    """Source is UTF-8/LF; Windows PowerShell needs BOM, cmd uses CRLF.
    The durable job spec retains the original source; the temporary file is
    not in the worktree and is removed on every normal terminal path.
    """
    source = source.replace(chr(13) + chr(10), chr(10)).replace(chr(13), chr(10))
    with tempfile.TemporaryDirectory(prefix="step-", dir=runtime_dir) as td:
        path = Path(td)
        if shell == "python":
            script = path / "step.py"
            script.write_bytes(source.encode("utf-8"))
            argv = [background_python(), "-c", "import sys; p=sys.argv.pop(1); exec(compile(open(p, 'rb').read(), p, 'exec'))", str(script)]
        elif shell == "bash":
            script = path / "step.sh"
            script.write_bytes(source.encode("utf-8"))
            argv = ["bash", str(script)]
        elif shell == "powershell":
            script = path / "step.ps1"
            script.write_bytes(source.encode("utf-8-sig"))
            executable = shutil.which("powershell") or shutil.which("pwsh")
            script_path = str(script)
            if not executable:
                executable = shutil.which("powershell.exe")
                if not executable:
                    raise FileNotFoundError("PowerShell executable not found")
                script_path = _win_path(script)
            # Keep the existing inline-command execution model and policy;
            # -File is blocked by the owner host's normal execution policy.
            # The fixed loader contains only the encoded temporary path.
            path64 = base64.b64encode(script_path.encode("utf-8")).decode("ascii")
            loader = ("$p=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + path64 +
                      "')); & ([ScriptBlock]::Create([IO.File]::ReadAllText($p))); if (-not $?) { exit 1 }")
            encoded = base64.b64encode(loader.encode("utf-16-le")).decode("ascii")
            argv = [executable, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        elif shell == "cmd":
            script = path / "step.cmd"
            script.write_bytes(("@chcp 65001 >nul" + chr(10) + source).replace(chr(10), chr(13)+chr(10)).encode("utf-8"))
            # cmd receives only a trusted file path, not user source.
            argv = ["cmd.exe", "/d", "/c", _win_path(script)]
        else:
            raise ValueError("unknown shell")
        yield argv
