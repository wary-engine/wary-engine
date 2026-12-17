<#
.SYNOPSIS
Invoke the bounded 3-tier Live Librarian reconciliation pipeline.
#>
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    $py = if (Test-Path ".venv/Scripts/python.exe") { ".venv/Scripts/python.exe" } else { "python" }
    & $py -m wary.librarian.reconcile_pipeline @args
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
