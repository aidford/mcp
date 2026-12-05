"""Execute source as a file, never as nested shell-quoted text."""
from contextlib import contextmanager
from pathlib import Path
import os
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
            argv = [background_python(), str(script)]
        elif shell == "bash":
            script = path / "step.sh"
            script.write_bytes(source.encode("utf-8"))
            argv = ["bash", str(script)]
        elif shell == "powershell":
            script = path / "step.ps1"
            # Preserve failing final command semantics of -Command.
            source += chr(10) + "if (-not $?) { exit 1 }" + chr(10)
            script.write_bytes(source.encode("utf-8-sig"))
            executable = shutil.which("powershell") or shutil.which("pwsh")
            if executable:
                argv = [executable, "-NoProfile", "-NonInteractive", "-File", str(script)]
            else:
                executable = shutil.which("powershell.exe")
                if not executable:
                    raise FileNotFoundError("PowerShell executable not found")
                argv = [executable, "-NoProfile", "-NonInteractive", "-File", _win_path(script)]
        elif shell == "cmd":
            script = path / "step.cmd"
            script.write_bytes(("@chcp 65001 >nul" + chr(10) + source).replace(chr(10), chr(13)+chr(10)).encode("utf-8"))
            # cmd receives only a trusted file path, not user source.
            argv = ["cmd.exe", "/d", "/c", _win_path(script)]
        else:
            raise ValueError("unknown shell")
        yield argv
