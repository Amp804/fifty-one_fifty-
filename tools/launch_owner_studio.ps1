param([switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
trap { Write-Host ('Studio startup failed: ' + $_.Exception.Message) -ForegroundColor Red; exit 1 }

$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$projectHome = 'G:\Programs\fifty_one_fifty'
$python = Join-Path $projectHome 'venvs\core\Scripts\python.exe'
$workspaceRoot = Join-Path $projectHome 'organization\studio'
$archiveRoot = Join-Path $projectHome 'archives\organization'
$config = Join-Path $env:LOCALAPPDATA 'FiftyOneFifty\config.json'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Existing core Python is missing: $python" }
if (-not (Test-Path -LiteralPath $config -PathType Leaf)) { throw "Existing Studio configuration is missing: $config" }
if (-not (Test-Path -LiteralPath (Join-Path $workspaceRoot 'active.txt') -PathType Leaf)) { throw 'The existing organizational workspace pointer is missing. No new workspace was created.' }

$env:PYTHONPATH = "$repo\src;$repo"
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE = '1'
$env:LIBRARY_MANAGER_CONFIG = $config
$env:STUDIO_ORGANIZATION_ROOT = $workspaceRoot
$env:STUDIO_ORGANIZATION_ARCHIVE = $archiveRoot

$expected = & $python -B -c 'from library_manager.config import load_config; from library_manager import studio_organization as org; c=load_config(); p,i=org.validated_catalog(c); w=org.selected_workspace(p); org.verify(w); assert w.instance==i; print(w.workspace_id, i)'
if ($LASTEXITCODE -ne 0 -or -not $expected) { throw 'The configured catalog or existing organizational workspace did not verify.' }
$ids = ([string]$expected).Trim().Split(' ')
if ($ids.Count -ne 2) { throw 'The existing workspace identity could not be read.' }

$pointer = Join-Path $workspaceRoot 'studio-server.json'
if (Test-Path -LiteralPath $pointer -PathType Leaf) {
    try {
        $saved = Get-Content -LiteralPath $pointer -Raw | ConvertFrom-Json
        $port = [int]$saved.port
        if ($port -ge 1 -and $port -le 65535 -and $saved.workspace_id -eq $ids[0] -and $saved.catalog_id -eq $ids[1]) {
            $identity = Invoke-RestMethod -Uri "http://127.0.0.1:$port/studio/backup/identity?profile=organization" -TimeoutSec 2
            if ($identity.workspace_id -eq $ids[0] -and $identity.catalog_id -eq $ids[1] -and $identity.launch_id -eq $saved.launch_id) {
                $url = "http://127.0.0.1:$port/studio?profile=organization&pilot=1"
                Write-Host "Existing Studio is ready: $url"
                if (-not $NoBrowser) { Start-Process -FilePath $url | Out-Null }
                exit 0
            }
        }
    } catch { Write-Host 'Saved server location is stale; starting Studio normally.' }
}

Write-Host 'Opening the existing read-only catalog and organizational workspace.'
Write-Host "Python: $python"
Write-Host "Workspace: $workspaceRoot"
if ($NoBrowser) { & $python -B -m tools.launch_studio_workspace --no-browser }
else { & $python -B -m tools.launch_studio_workspace }
if ($LASTEXITCODE -ne 0) { throw 'Studio could not start. Another Studio window may hold the workspace lock.' }
