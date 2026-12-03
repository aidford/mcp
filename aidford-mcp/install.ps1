$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$core = Join-Path (Split-Path -Parent $root) 'aidford-core'
if (!(Test-Path (Join-Path $core 'pyproject.toml'))) { throw 'Core package missing' }
if (!(Get-Command git -ErrorAction SilentlyContinue)) { throw 'Git is required' }
$dest = Join-Path $env:LOCALAPPDATA 'AidfordMCP\venv'
if (!(Test-Path (Join-Path $dest 'Scripts\python.exe'))) {
    python -m venv $dest
    if ($LASTEXITCODE) { throw 'venv creation failed' }
}
$python = Join-Path $dest 'Scripts\python.exe'
& $python -m pip install --disable-pip-version-check "$core[test,analysis]" $root
if ($LASTEXITCODE) { throw 'Installation failed' }
& (Join-Path $dest 'Scripts\aidford-mcp.exe') --help
if ($LASTEXITCODE) { throw 'Smoke check failed' }
Write-Host "MCP executable: $(Join-Path $dest 'Scripts\aidford-mcp.exe')"
