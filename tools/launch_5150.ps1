param([ValidateSet('menu','demo','real','configure')][string]$Mode = 'menu', [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
trap { Write-Host ('Startup failed: ' + $_.Exception.Message) -ForegroundColor Red; exit 1 }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Run Setup_5150.bat first. The private Python environment is missing.' }
$homePath = if ($env:FIFTYONEFIFTY_HOME) { $env:FIFTYONEFIFTY_HOME } elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'FiftyOneFifty' } else { throw 'LOCALAPPDATA is missing. Set FIFTYONEFIFTY_HOME.' }
$realConfig = if ($env:FIFTYONEFIFTY_REAL_CONFIG) { $env:FIFTYONEFIFTY_REAL_CONFIG } else { Join-Path $homePath 'real_library_config.json' }
$env:PYTHONPATH = "$repo\src;$repo"
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE = '1'
if ($Mode -eq 'menu') {
    Write-Host '5150 Studio'
    Write-Host '1. Explore the synthetic demonstration (gallery, People, attributes, filters, saved searches)'
    Write-Host '2. Configure an existing library (requires a compatible catalog with asset identities)'
    Write-Host '3. Open the explicitly configured real workspace'
    Write-Host 'New-library import, AI inference, and automated recognition are not part of core setup.'
    $choice = Read-Host 'Choose 1, 2, or 3'
    $Mode = switch ($choice) { '1' {'demo'} '2' {'configure'} '3' {'real'} default {throw 'Choose 1, 2, or 3.'} }
}
if ($Mode -eq 'demo') {
    $area = Join-Path $homePath 'demonstrations'
    & (Join-Path $PSScriptRoot 'launch_people_fixture.ps1') -Python $python -RunRoot $area -NoBrowser:$NoBrowser
    exit $LASTEXITCODE
}
if ($Mode -eq 'configure') {
    if (Test-Path -LiteralPath $realConfig) {
        Write-Host "Existing configuration preserved: $realConfig"
        Write-Host 'Use the root configuration utility to edit it; no database path was overwritten.'
        & $python -m library_manager.tools.root_config_utility --config $realConfig gui
        exit $LASTEXITCODE
    }
    $database = Read-Host 'Full path to an existing compatible library SQLite catalog'
    if (-not [System.IO.Path]::IsPathRooted($database) -or -not (Test-Path -LiteralPath $database -PathType Leaf)) { throw 'Enter the full path to an existing SQLite catalog. No configuration was created.' }
    $demoArea = Join-Path $homePath 'demonstrations'
    if ([System.IO.Path]::GetFullPath($database).StartsWith([System.IO.Path]::GetFullPath($demoArea) + [System.IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) { throw 'The synthetic catalog cannot be selected as a real library.' }
    & $python -m library_manager.tools.root_config_utility --config $realConfig init --production-db $database
    if ($LASTEXITCODE -ne 0) { throw 'Could not initialize the real-library configuration.' }
    Write-Host "Configuration created: $realConfig"
    Write-Host 'Add logical image roots through the root configuration utility before opening the real workspace.'
    & $python -m library_manager.tools.root_config_utility --config $realConfig gui
    exit $LASTEXITCODE
}
if (-not (Test-Path -LiteralPath $realConfig -PathType Leaf)) { throw 'No real library is configured. Choose option 2 first; demonstration mode is available now.' }
$env:LIBRARY_MANAGER_CONFIG = $realConfig
$env:STUDIO_ORGANIZATION_ROOT = Join-Path $homePath 'organization\studio'
$env:STUDIO_ORGANIZATION_ARCHIVE = Join-Path $homePath 'archives\organization'
Write-Host 'Opening the explicitly configured read-only catalog and separate organizational workspace.'
if ($NoBrowser) { & $python -B -m tools.launch_studio_workspace --no-browser }
else { & $python -B -m tools.launch_studio_workspace }
exit $LASTEXITCODE
