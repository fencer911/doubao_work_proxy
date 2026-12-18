$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Script = Join-Path $Root "scripts/capture-runtime.mjs"
$Runtime = Join-Path $Root "runtime"

node $Script --output-dir $Runtime @args
exit $LASTEXITCODE
