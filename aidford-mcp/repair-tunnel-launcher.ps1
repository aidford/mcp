param(
    [Parameter(Mandatory=$true)][string]$InstallRoot,
    [switch]$Check
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $InstallRoot).Path
$path = Join-Path $root 'Run-AidfordTunnel.ps1'
$marker = '# Aidford windowless tunnel attach v1'
$anchor = "Add-Content " + '$log' + " ('Startup '+(Get-Date -Format o))"
$guard = @'
# Aidford windowless tunnel attach v1
try {
    $expected = [IO.Path]::GetFullPath((Join-Path $r 'tunnel-runtime\tunnel-client-runtime.exe'))
    $owner = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $session = [Diagnostics.Process]::GetCurrentProcess().SessionId
    $matches = @(Get-CimInstance Win32_Process -Filter "Name='tunnel-client-runtime.exe'" -ErrorAction Stop | Where-Object {
        $_.ExecutablePath -and [IO.Path]::GetFullPath($_.ExecutablePath) -eq $expected -and $_.SessionId -eq $session
    })
    if ($matches.Count -gt 1) { throw 'Ambiguous tunnel process' }
    if ($matches.Count -eq 1) {
        $existing = $matches[0]
        $sid = (Invoke-CimMethod -InputObject $existing -MethodName GetOwnerSid -ErrorAction Stop).Sid
        if ($sid -ne $owner -or $existing.CommandLine -notmatch 'tunnel-mcp-wrapper\.py') {
            throw 'Tunnel process identity mismatch'
        }
        $process = [Diagnostics.Process]::GetProcessById([int]$existing.ProcessId)
        try {
            $null = $process.Handle
            if ($process.Path -ne $expected -or $process.SessionId -ne $session) {
                throw 'Tunnel process changed'
            }
            Add-Content $log ('Attached existing tunnel PID '+$process.Id)
            $process.WaitForExit()
            Add-Content $log ('Attached tunnel exited '+$process.ExitCode)
        } finally { $process.Dispose() }
        exit 1
    }
} catch {
    Add-Content $log ('Attach preflight failed: '+$_.Exception.GetType().Name)
    exit 1
}
'@
$before = [IO.File]::ReadAllText($path)
function Assert-Syntax([string]$source) {
    $tokens=$null; $errors=$null
    $null=[System.Management.Automation.Language.Parser]::ParseInput($source,[ref]$tokens,[ref]$errors)
    if ($errors.Count) { throw 'Launcher syntax invalid' }
}
Assert-Syntax $before
if ($before.Contains($marker)) {
    if (-not $before.Contains($guard.TrimEnd())) { throw 'Existing attach guard differs; review manually' }
    Write-Output 'Launcher already repaired.'
    exit 0
}
# Recognize the already deployed v1 guard without overwriting a locally verified repair.
if ($before.Contains('# Reuse the existing owner-bound tunnel after a scheduler restart.')) {
    if ($before -notmatch 'GetOwnerSid' -or $before -notmatch 'WaitForExit\(\)' -or $before -notmatch 'Ambiguous tunnel process') {
        throw 'Existing attach guard differs; review manually'
    }
    Write-Output 'Existing owner-bound attach guard present; no change.'
    exit 0
}
if (([regex]::Matches($before,[regex]::Escape($anchor))).Count -ne 1 -or
    -not $before.Contains('$r=$PSScriptRoot') -or
    -not $before.Contains('Start-AidfordTunnel.ps1')) {
    throw 'Unsupported launcher layout; no changes made'
}
$after = $before.Replace($anchor,$anchor+[Environment]::NewLine+$guard.TrimEnd())
Assert-Syntax $after
if ($Check) { Write-Output 'Launcher eligible; no changes made.'; exit 0 }
# File.Replace keeps a rollback copy and atomically replaces the launcher on NTFS.
# No task registration, restart, credential access or process termination.
$originalHash = (Get-FileHash -LiteralPath $path).Hash
$id = [guid]::NewGuid().ToString('N')
$temp = $path+'.tmp-'+$id
$backup = $path+'.before-attach-'+$id
try {
    [IO.File]::WriteAllText($temp,$after,(New-Object Text.UTF8Encoding($false)))
    if ((Get-FileHash -LiteralPath $path).Hash -ne $originalHash) { throw 'Launcher changed during repair' }
    [IO.File]::Replace($temp,$path,$backup)
    Write-Output 'Launcher repaired. Existing processes and tasks unchanged.'
} finally {
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force }
}
