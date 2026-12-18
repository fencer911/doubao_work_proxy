param(
    [string]$ListenHost = "0.0.0.0",
    [int]$Port = 8766,
    [switch]$AllowRemote
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$EnvFile = Join-Path $Root ".env"

if (Test-Path $EnvFile -PathType Leaf) {
    foreach ($Line in Get-Content $EnvFile) {
        $Value = $Line.Trim()
        if (!$Value -or $Value.StartsWith("#")) { continue }
        $Parts = $Value.Split("=", 2)
        if ($Parts.Count -eq 2) {
            [Environment]::SetEnvironmentVariable($Parts[0].Trim(), $Parts[1].Trim(' ', '"', "'"), "Process")
        }
    }
}

$Runtime = if ($env:DOUBAO_RUNTIME_DIR) { $env:DOUBAO_RUNTIME_DIR } else { Join-Path $Root "runtime" }
New-Item -ItemType Directory -Force -Path (Join-Path $Runtime "workspace") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $HOME "DoubaoWork/chats") | Out-Null

$Defaults = @{
    DOUBAO_BASE_URL = "https://www.doubao.com"
    DOUBAO_TIMEOUT = "2400"
    DOUBAO_TRANSPORT = "http"
    DOUBAO_GENERATION_MODE = "protocol"
    DOUBAO_TOOL_LOCAL = "1"
    DOUBAO_BDMS_PAGE_ID = "26930"
    DOUBAO_BDMS_AID = "0"
    DOUBAO_BDMS_SDK_VERSION = "1.0.1.20-alpha.14"
    DOUBAO_CAPTURE_DIR = $Runtime
    DOUBAO_COOKIE_FILE = (Join-Path $Runtime "cookie.txt")
    DOUBAO_HEADERS_FILE = (Join-Path $Runtime "headers.json")
    DOUBAO_BODY_TEMPLATE = (Join-Path $Runtime "request-body.json")
    DOUBAO_BDMS_PROFILE_FILE = (Join-Path $Runtime "bdms-profile.json")
    DOUBAO_TOOL_DEVICE_ID_FILE = (Join-Path $Runtime "device-id.txt")
    DOUBAO_TOOL_WORKSPACE_ROOT = (Join-Path $HOME "DoubaoWork/chats")
    PYTHONDONTWRITEBYTECODE = "1"
}

foreach ($Entry in $Defaults.GetEnumerator()) {
    if (![Environment]::GetEnvironmentVariable($Entry.Key, "Process")) {
        [Environment]::SetEnvironmentVariable($Entry.Key, [string]$Entry.Value, "Process")
    }
}

$Required = @(
    $env:DOUBAO_COOKIE_FILE,
    $env:DOUBAO_HEADERS_FILE,
    $env:DOUBAO_BODY_TEMPLATE,
    $env:DOUBAO_BDMS_PROFILE_FILE,
    $env:DOUBAO_TOOL_DEVICE_ID_FILE
)
foreach ($Path in $Required) {
    if (!(Test-Path $Path -PathType Leaf)) { throw "missing required runtime file: $Path" }
}
if (!$env:DOUBAO_QUERY -and !(Test-Path (Join-Path $Runtime "query.txt") -PathType Leaf)) {
    throw "missing runtime/query.txt or DOUBAO_QUERY"
}
if (!$env:DOUBAO_MS_TOKEN_FILE -and (Test-Path (Join-Path $Runtime "ms-token.txt") -PathType Leaf)) {
    $env:DOUBAO_MS_TOKEN_FILE = Join-Path $Runtime "ms-token.txt"
}

$Arguments = @((Join-Path $Root "src/doubao_media_proxy.py"), "serve", "--host", $ListenHost, "--port", $Port)
if ($AllowRemote -or $ListenHost -notin @("127.0.0.1", "::1", "localhost")) { $Arguments += "--allow-remote" }
python @Arguments
