"""Offline installer contract: preserve owner configuration; no live process changes."""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tomllib
import pytest

ROOT = Path(__file__).resolve().parents[2]
REPAIR = ROOT / "aidford-mcp" / "repair-tunnel-launcher.ps1"
MARKER = "# Aidford windowless tunnel attach v1"
PS = shutil.which("pwsh.exe") or "powershell.exe"


def test_core_pin_is_windowless_candidate():
    pin = (ROOT / "CORE_REVISION").read_text().strip()
    assert re.fullmatch("[0-9a-f]{40}", pin)
    from aidford_core.process import background_process_options
    options = background_process_options()
    assert options == ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {})
    data = tomllib.loads((ROOT / "aidford-mcp" / "pyproject.toml").read_text())
    assert "aidford-core==0.4.6" in data["project"]["dependencies"]


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell only")
def test_repair_is_idempotent_and_preserves_launcher(tmp_path):
    p = tmp_path / "Run-AidfordTunnel.ps1"
    old = '''$ErrorActionPreference='Continue'
$r=$PSScriptRoot
$log=Join-Path $r 'tunnel-task.log'
Add-Content $log ('Startup '+(Get-Date -Format o))
try {
  & (Join-Path $r 'Start-AidfordTunnel.ps1') *> $null
  Add-Content $log ('Exit '+$LASTEXITCODE)
  exit $LASTEXITCODE
} catch { exit 1 }
'''
    p.write_text(old, encoding="utf8", newline="\n")
    before = p.read_bytes()
    args = [PS, "-NoProfile", "-NonInteractive", "-File", str(REPAIR),
            "-InstallRoot", str(tmp_path)]
    def run(*more):
        return subprocess.run(args+list(more), capture_output=True, text=True,
                              creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
    assert run("-Check").returncode == 0
    assert p.read_bytes() == before
    out = run()
    assert out.returncode == 0, out.stderr
    after = p.read_bytes()
    assert MARKER.encode() in after
    assert b"GetOwnerSid" in after and b"WaitForExit()" in after
    assert b"Start-AidfordTunnel.ps1" in after
    backups = list(tmp_path.glob("Run-AidfordTunnel.ps1.before-attach-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == before
    assert run().returncode == 0
    assert p.read_bytes() == after
    assert len(list(tmp_path.glob("Run-AidfordTunnel.ps1.before-attach-*"))) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell only")
def test_repair_refuses_unknown_launcher(tmp_path):
    p = tmp_path / "Run-AidfordTunnel.ps1"
    p.write_text("Write-Output 'unrelated launcher'\n", encoding="utf8")
    before = p.read_bytes()
    r = subprocess.run([PS,"-NoProfile","-NonInteractive","-File",str(REPAIR),
                        "-InstallRoot",str(tmp_path)], capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
    assert r.returncode != 0
    assert b"Unsupported launcher layout" in r.stderr, r.stderr
    assert p.read_bytes() == before
    assert not list(tmp_path.glob("*.before-attach-*"))
