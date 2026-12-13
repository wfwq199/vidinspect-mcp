# Windows entry point for the shared test runner.
param([string]$Python, [ValidateSet("mcp","manager","all")][string]$Suite="all")
$ErrorActionPreference = "Stop"
if (-not $Python) { $Python = Join-Path (Split-Path $PSScriptRoot) "mcp\.venv\Scripts\python.exe" }
& $Python -B (Join-Path $PSScriptRoot "run.py") --suite $Suite
exit $LASTEXITCODE
