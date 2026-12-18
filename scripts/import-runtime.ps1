param(
    [Parameter(Mandatory = $true)]
    [string]$Source
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Target = Join-Path $Root "runtime"
New-Item -ItemType Directory -Force -Path (Join-Path $Target "workspace") | Out-Null

$Names = @(
    "cookie.txt",
    "headers.json",
    "request-body.json",
    "query.txt",
    "bdms-profile.json",
    "device-id.txt",
    "ms-token.txt"
)

$Copied = 0
foreach ($Name in $Names) {
    $InputPath = Join-Path $Source $Name
    if (Test-Path $InputPath -PathType Leaf) {
        Copy-Item -Force $InputPath (Join-Path $Target $Name)
        $Copied += 1
    }
}

Write-Output "runtime_imported files=$Copied target=$Target"
