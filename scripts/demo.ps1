param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BackendDir = Join-Path $RepoRoot "apps\backend"

if (-not (Test-Path (Join-Path $BackendDir ".venv"))) {
    Write-Host "[demo] Installing Python backend dependencies via uv..."
    Push-Location $BackendDir
    try {
        & uv sync --locked
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } finally {
        Pop-Location
    }
}

if (-not (Test-Path (Join-Path $RepoRoot "node_modules"))) {
    Write-Host "[demo] Installing frontend dependencies via npm..."
    Push-Location $RepoRoot
    try {
        & npm.cmd install
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } finally {
        Pop-Location
    }
}

Push-Location $BackendDir
try {
    & uv run --frozen python (Join-Path $RepoRoot "scripts\demo_sandbox.py") @ExtraArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
