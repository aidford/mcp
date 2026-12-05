param([string]$CoreSource = "")
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$pin = (Get-Content (Join-Path (Split-Path -Parent $root) 'CORE_REVISION') -Raw).Trim()
if ($pin -notmatch '^[0-9a-f]{40}$') { throw 'Invalid Core source revision' }
$temp = $null
try {
    if (!$CoreSource) {
        $temp = Join-Path ([System.IO.Path]::GetTempPath()) ("aidford-core-" + [guid]::NewGuid().ToString("N"))
        git clone --no-checkout https://github.com/aidford/core.git $temp
        if ($LASTEXITCODE) { throw 'Core clone failed; use existing Git authorization' }
        git -C $temp checkout --detach $pin
        if ($LASTEXITCODE) { throw 'Core revision unavailable' }
        $CoreSource = $temp
    }
    $CoreSource = (Resolve-Path $CoreSource).Path
    if ((git -C $CoreSource rev-parse HEAD) -ne $pin -or (git -C $CoreSource status --porcelain)) {
        throw 'CoreSource must be a clean checkout of CORE_REVISION'
    }
    $dest = Join-Path $env:LOCALAPPDATA 'AidfordMCP\venv'
    if (!(Test-Path (Join-Path $dest 'Scripts\python.exe'))) {
        python -m venv $dest
        if ($LASTEXITCODE) { throw 'venv creation failed' }
    }
    $python = Join-Path $dest 'Scripts\python.exe'
    & $python -m pip install --disable-pip-version-check "$CoreSource[test,analysis]" $root
    if ($LASTEXITCODE) { throw 'Installation failed' }
    & $python -m pip check
    if ($LASTEXITCODE) { throw 'Dependency verification failed' }
    & (Join-Path $dest 'Scripts\aidford-mcp.exe') --help
    if ($LASTEXITCODE) { throw 'Smoke check failed' }
    Write-Host "MCP executable: $(Join-Path $dest 'Scripts\aidford-mcp.exe')"
} finally {
    if ($temp -and (Test-Path $temp)) { Remove-Item -LiteralPath $temp -Recurse -Force }
}
