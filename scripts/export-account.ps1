[CmdletBinding()]
param(
    [string]$Account,
    [string]$CdpUrl = "http://127.0.0.1:9222",
    [Nullable[int]]$AdapterPort,
    [string]$AccountsDir,
    [string]$ProfileFile,
    [string]$TargetId,
    [string]$PythonPath,
    [int]$TimeoutSeconds = 180,
    [switch]$Refresh,
    [switch]$Replace,
    [switch]$Archive,
    [switch]$SelfTest
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$Candidates = @(
    @{ Command = "py"; Prefix = @("-3") },
    @{ Command = "python"; Prefix = @() },
    @{ Command = "python3"; Prefix = @() }
)
if ($PythonPath) { $Candidates = @(@{ Command = $PythonPath; Prefix = @() }) }
$Launcher = $null
$PythonPrefix = @()
$Failures = @()
foreach ($Candidate in $Candidates) {
    $Found = Get-Command $Candidate.Command -CommandType Application -ErrorAction SilentlyContinue
    if (-not $Found) {
        $Failures += "$($Candidate.Command): not found"
        continue
    }
    $ProbePrefix = @($Candidate.Prefix)
    try {
        $Version = @(& $Found.Source @ProbePrefix -c "import sys; print(sys.version.split()[0]); sys.exit(0 if sys.version_info >= (3,10) else 1)" 2>&1)
        if ($LASTEXITCODE -eq 0) {
            $Launcher = $Found
            $PythonPrefix = $ProbePrefix
            break
        }
        $Failures += "$($Candidate.Command): $($Version -join ' ') (exit $LASTEXITCODE)"
    } catch {
        $Failures += "$($Candidate.Command): failed to execute"
    }
}
if (-not $Launcher) {
    throw "No usable Python 3.10+ found. Tried: $($Failures -join '; '). Install Python 3.12, reopen PowerShell, or pass -PythonPath 'C:\Path\To\python.exe'."
}
$Node = Get-Command node -CommandType Application -ErrorAction SilentlyContinue
if (-not $Node) { throw "Install Node.js 22+ and add it to PATH." }
& $Node.Source -e "process.exit(Number(process.versions.node.split('.')[0]) >= 22 ? 0 : 1)"
if ($LASTEXITCODE -ne 0) { throw "Node.js 22+ is required." }

if ($SelfTest) {
    & $Node.Source (Join-Path $PSScriptRoot "capture-profile.mjs") --selftest
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $Node.Source (Join-Path $PSScriptRoot "test-capture-profile.mjs")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $Node.Source (Join-Path $PSScriptRoot "capture-runtime.mjs") --selftest
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $Launcher.Source @PythonPrefix -B (Join-Path $PSScriptRoot "test-export-account.py")
    exit $LASTEXITCODE
}

$Arguments = @((Join-Path $PSScriptRoot "export-account.py"), "--cdp-url", $CdpUrl,
               "--timeout", [string]$TimeoutSeconds)
if ($Account) { $Arguments += @("--account", $Account) }
if ($null -ne $AdapterPort) { $Arguments += @("--adapter-port", [string]$AdapterPort) }
if ($AccountsDir) { $Arguments += @("--accounts-dir", $AccountsDir) }
if ($ProfileFile) { $Arguments += @("--profile-file", $ProfileFile) }
if ($TargetId) { $Arguments += @("--target-id", $TargetId) }
if ($Refresh) { $Arguments += "--refresh" }
if ($Replace) { $Arguments += "--replace" }
if ($Archive) { $Arguments += "--archive" }
& $Launcher.Source @PythonPrefix @Arguments
exit $LASTEXITCODE
