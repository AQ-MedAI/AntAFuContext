$ErrorActionPreference = 'Stop'
$scriptPath = Join-Path $PSScriptRoot 'scripts/install.py'
if ($env:AFU_INSTALL_PYTHON) {
    & $env:AFU_INSTALL_PYTHON $scriptPath @args
} elseif (Get-Command py.exe -ErrorAction SilentlyContinue) {
    & py.exe -3 $scriptPath @args
} elseif (Get-Command python.exe -ErrorAction SilentlyContinue) {
    & python.exe $scriptPath @args
} else {
    throw 'Python 3.11+ is required. Install Python, then reopen PowerShell.'
}
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
