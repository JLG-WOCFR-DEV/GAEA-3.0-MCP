$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$env:UV_PROJECT_ENVIRONMENT = ".venv-verify"

Write-Host "=== 1/4 RUFF ==="
uv run ruff check src tests
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "`n=== 2/4 PYRIGHT ==="
uv run pyright src
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "`n=== 3/4 CROSSHAIR (Z3 symbolic verification) ==="
uv run crosshair check gaea_mcp.core.contracts
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "`n=== 4/4 PYTEST + HYPOTHESIS ==="
uv run pytest --basetemp="$env:TEMP\gaea-mcp-pytest" -q
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "`nOK: Gaea-mcp verification complete."
