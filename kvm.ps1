param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$KvmArgs
)

$exe = Join-Path $PSScriptRoot ".venv\Scripts\hidkvm.exe"
if (Test-Path $exe) {
    & $exe @KvmArgs
    exit $LASTEXITCODE
}

& uv run --project $PSScriptRoot hidkvm @KvmArgs
exit $LASTEXITCODE
