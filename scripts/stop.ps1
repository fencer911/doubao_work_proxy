param(
    [int]$Port = 0,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$EnvFile = Join-Path $Root ".env"

if ($Port -le 0) {
    $Port = 8765
    if (Test-Path $EnvFile -PathType Leaf) {
        foreach ($Line in Get-Content $EnvFile) {
            if ($Line -match '^\s*(?:export\s+)?PORT\s*=\s*(.+?)\s*$') {
                $Raw = $Matches[1].Trim().Trim('"', "'")
                $Parsed = 0
                if ([int]::TryParse($Raw, [ref]$Parsed) -and $Parsed -gt 0) { $Port = $Parsed }
            }
        }
    }
}

$Listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
if ($Listeners.Count -eq 0) {
    Write-Host "adapter not running on port $Port"
    exit 0
}

$Targets = @()
foreach ($ProcessId in ($Listeners | Select-Object -ExpandProperty OwningProcess -Unique)) {
    $ProcessInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    if (!$ProcessInfo) { continue }
    if ($ProcessInfo.CommandLine -and $ProcessInfo.CommandLine -match 'doubao_media_proxy\.py') {
        $Targets += $ProcessInfo
    } else {
        Write-Warning "port $Port is held by PID $ProcessId ($($ProcessInfo.Name)) which is not the adapter; skipping"
    }
}

if ($Targets.Count -eq 0) {
    Write-Warning "no adapter process found on port $Port"
    exit 1
}

foreach ($ProcessInfo in $Targets) {
    Write-Host "stopping adapter PID $($ProcessInfo.ProcessId) on port $Port"
    Stop-Process -Id $ProcessInfo.ProcessId -ErrorAction SilentlyContinue
}

$Deadline = (Get-Date).AddSeconds(10)
$Remaining = @($Targets | Where-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue })
while ($Remaining.Count -gt 0 -and (Get-Date) -lt $Deadline) {
    Start-Sleep -Milliseconds 200
    $Remaining = @($Remaining | Where-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue })
}

if ($Remaining.Count -gt 0) {
    if ($Force) {
        foreach ($ProcessInfo in $Remaining) {
            Write-Host "killing adapter PID $($ProcessInfo.ProcessId)"
            Stop-Process -Id $ProcessInfo.ProcessId -Force -ErrorAction SilentlyContinue
        }
    } else {
        $Ids = ($Remaining | ForEach-Object { $_.ProcessId }) -join ", "
        Write-Warning "adapter still running (PID $Ids); re-run with -Force"
        exit 1
    }
}

Write-Host "adapter stopped (port $Port)"
exit 0
