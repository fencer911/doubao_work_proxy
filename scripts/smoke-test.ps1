$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Pycache = Join-Path ([System.IO.Path]::GetTempPath()) ("doubao-adapter-pycache-" + [guid]::NewGuid())
New-Item -ItemType Directory -Force -Path $Pycache | Out-Null
$PreviousPycache = $env:PYTHONPYCACHEPREFIX
$env:PYTHONPYCACHEPREFIX = $Pycache

try {
    python -B (Join-Path $Root "work/doubao_bdms_primitives.py") --selftest
    python -B (Join-Path $Root "src/doubao_bdms_signer.py") selftest
    python -B (Join-Path $Root "src/doubao_media_proxy.py") selftest
    python -B (Join-Path $Root "scripts/device-identity.py") selftest
    python -B (Join-Path $Root "doubao_media_client.py") --help | Out-Null
    python -B (Join-Path $Root "scripts/capture-accounts.py") --selftest
    if (Get-Command node -ErrorAction SilentlyContinue) {
        node (Join-Path $Root "scripts/capture-profile.mjs") --selftest
        node (Join-Path $Root "scripts/test-capture-profile.mjs")
        node (Join-Path $Root "scripts/capture-runtime.mjs") --selftest
    }
    else {
        Write-Output "capture_runtime_selftest: skipped (node not installed)"
    }
    python -m py_compile `
        (Join-Path $Root "doubao_media_client.py") `
        (Join-Path $Root "scripts/device-identity.py") `
        (Join-Path $Root "scripts/capture-accounts.py") `
        (Join-Path $Root "src/doubao_device_identity.py") `
        (Join-Path $Root "src/doubao_media_proxy.py") `
        (Join-Path $Root "src/doubao_bdms_signer.py") `
        (Join-Path $Root "work/doubao_bdms_primitives.py")
    Write-Output "package_smoke_test: ok"
}
finally {
    $env:PYTHONPYCACHEPREFIX = $PreviousPycache
    Remove-Item -Recurse -Force $Pycache -ErrorAction SilentlyContinue
}
