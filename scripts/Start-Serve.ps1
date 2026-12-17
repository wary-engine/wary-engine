<#
.SYNOPSIS
Launch the read-only Wary Engine MCP server over local config.
#>
[CmdletBinding(PositionalBinding=$false)]
param(
    [string]$Config,
    [Parameter(ValueFromRemainingArguments=$true)]
    [string[]]$ServeArgs = @()
)
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    $py = if (Test-Path ".venv/Scripts/python.exe") { ".venv/Scripts/python.exe" } else { "python" }
    if ($Config) { $ServeArgs = @('--config', $Config) + $ServeArgs }
    & $py -m wary.recall.serve @ServeArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
