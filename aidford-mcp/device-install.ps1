<#
Attach this Windows computer to the owner's remote Aidford MCP as a device (MCP-113).

Creates a small virtual environment (no Core needed), enrolls the device once (the owner approves it in the
browser and types the code shown here), registers a windowless start at logon for the current user and starts it.
No administrator rights and no inbound port are needed.

  powershell -NoProfile -File .\aidford-mcp\device-install.ps1 -Server https://<mcp-host>
  powershell -NoProfile -File .\aidford-mcp\device-install.ps1 -Uninstall

Kill switch at any time: aidford-mcp device disable (then enable), or device stop.
#>
param(
    [string]$Server = "",
    [string]$Name = "laptop",
    [string]$Workdir = "",
    [switch]$NoStart,
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$venv = Join-Path $env:LOCALAPPDATA 'AidfordMCP\device-venv'
$python = Join-Path $venv 'Scripts\python.exe'

function Invoke-Device {
    & $python -m aidford_mcp.device @args
    if ($LASTEXITCODE) { throw "aidford-mcp device $($args -join ' ') failed" }
}

if ($Uninstall) {
    if (Test-Path $python) {
        Invoke-Device autostart remove
        Invoke-Device stop
    }
    Write-Host 'Autostart removed and the device stopped. Its key stays: run "device forget" to delete it, and revoke it on the server.'
    return
}

if (!(Test-Path $python)) {
    python -m venv $venv
    if ($LASTEXITCODE) { throw 'venv creation failed' }
}
& $python -m pip install --disable-pip-version-check --quiet --upgrade "httpx>=0.28,<1" "pyjwt[crypto]>=2.10,<3"
if ($LASTEXITCODE) { throw 'Dependency installation failed' }
# A copy, not an editable install: the running device does not change when this checkout does.
& $python -m pip install --disable-pip-version-check --quiet --no-deps --force-reinstall $root
if ($LASTEXITCODE) { throw 'Package installation failed' }

$status = & $python -m aidford_mcp.device status | ConvertFrom-Json
if (-not $status.enrolled) {
    if (-not $Server) { throw 'Pass -Server https://<mcp-host> for the first enrollment' }
    $enroll = @('enroll', '--server', $Server, '--name', $Name)
    if ($Workdir) { $enroll += @('--workdir', $Workdir) }
    Invoke-Device @enroll
}
if ($status.running_pid) { Invoke-Device stop }
Invoke-Device autostart install
if (-not $NoStart) { Invoke-Device start }
Invoke-Device status
