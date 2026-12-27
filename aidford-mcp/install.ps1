# Installs aidford-mcp from this checkout into its own virtual environment. Nothing private is needed.
# -CoreSource is only for the maintainers' owner mode: a clean checkout of CORE_REVISION.
param([string]$CoreSource = "")
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$packages = @($root)
if ($CoreSource) {
    $pin = (Get-Content (Join-Path (Split-Path -Parent $root) 'CORE_REVISION') -Raw).Trim()
    if ($pin -notmatch '^[0-9a-f]{40}$') { throw 'Invalid Core source revision' }
    $CoreSource = (Resolve-Path $CoreSource).Path
    if ((git -C $CoreSource rev-parse HEAD) -ne $pin -or (git -C $CoreSource status --porcelain)) {
        throw 'CoreSource must be a clean checkout of CORE_REVISION'
    }
    $packages = @("$CoreSource[test,analysis]", $root)
}
$dest = Join-Path $env:LOCALAPPDATA 'AidfordMCP\venv'
$python = Join-Path $dest 'Scripts\python.exe'
if (!(Test-Path $python)) {
    python -m venv $dest
    if ($LASTEXITCODE) { throw 'venv creation failed' }
}
& $python -m pip install --disable-pip-version-check @packages
if ($LASTEXITCODE) { throw 'Installation failed' }
& $python -m pip check
if ($LASTEXITCODE) { throw 'Dependency verification failed' }
$exe = Join-Path $dest 'Scripts\aidford-mcp.exe'
& $exe --help | Out-Null
if ($LASTEXITCODE) { throw 'Smoke check failed' }
Write-Host "MCP executable: $exe"
