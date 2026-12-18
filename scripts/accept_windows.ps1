param(
  [Parameter(Mandatory=$true)][string]$Package,
  [string]$Hosts = 'claude,pi,dsh'
)
$ErrorActionPreference = 'Stop'
$Package = (Resolve-Path $Package).Path
$Root = Join-Path $env:TEMP ('afu-windows-accept-' + (New-Guid))
New-Item -ItemType Directory -Path $Root | Out-Null
$OldRuntime=$env:AFU_RUNTIME_DIR
$OldPython=$env:AFU_PYTHON
try {
  $Node = (Get-Command node -ErrorAction Stop).Source
  if ($env:AFU_PYTHON) { $Python = (Resolve-Path $env:AFU_PYTHON).Path }
  else { $Python = (Get-Command python -ErrorAction Stop).Source }
  & $Python -c 'import sys; assert sys.version_info >= (3,11)'
  if ($LASTEXITCODE -ne 0) { throw 'Python 3.11+ required' }
  $Root = (& $Python -c 'import json,sys; from pathlib import Path; print(json.dumps(str(Path(sys.argv[1]).resolve())))' $Root) | ConvertFrom-Json
  if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve the isolated installation directory' }
  & $Python -c 'import shutil,sys; missing=[h for h in sys.argv[1].split(",") if h not in ("claude","pi","dsh") or not shutil.which(h)]; sys.exit("Missing or unsupported hosts: " + ", ".join(missing) if missing else 0)' $Hosts
  if ($LASTEXITCODE -ne 0) { throw 'Install the requested hosts or select installed hosts with -Hosts claude (or pi,dsh).' }
  $Npm = (Get-Command npm.cmd -ErrorAction Stop).Source
  & $Npm install --prefix $Root --ignore-scripts --no-audit --no-fund $Package
  if ($LASTEXITCODE -ne 0) { throw 'Sandbox npm installation failed' }
  $env:AFU_RUNTIME_DIR=Join-Path $Root 'runtime'
  $env:AFU_PYTHON=$Python
  $Entry=Join-Path $Root 'node_modules/afu-context/bin/afu.mjs'
  # Isolated config/state, no scheduled-task installation or normal host login changes.
  & $Python (Join-Path $PSScriptRoot 'smoke_distribution.py') $Entry --node-entry --hosts $Hosts
  if ($LASTEXITCODE -ne 0) { throw 'Sandbox acceptance failed' }
  @{package_sha256=(Get-FileHash $Package -Algorithm SHA256).Hash; hosts=$Hosts; package_flow='passed'; windows_codex='unsupported'; real_oauth='pending'; scheduled_task='pending'} | ConvertTo-Json | Set-Content -Encoding utf8 (Join-Path $Root 'result.json')
  Write-Host "PASS: isolated package install/status/remove and panel; result: $Root/result.json"
  Write-Host 'This does not prove real host chat, compression, cache hits, OAuth or scheduled-task startup.'
} finally {
  $env:AFU_RUNTIME_DIR=$OldRuntime
  $env:AFU_PYTHON=$OldPython
}
