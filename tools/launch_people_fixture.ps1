param([int]$Port = 8000, [string]$Python = 'G:\Programs\fifty_one_fifty\venvs\core\Scripts\python.exe')
$ErrorActionPreference = 'Stop'
$repoPath = Split-Path -Parent $PSScriptRoot
$fixture = 'G:\Programs\fifty_one_fifty\logs\runs\studio_people_phase1\people_editor_demo'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw 'Core Python was not found; pass -Python with the existing environment.' }
if ($Port -lt 1 -or $Port -gt 65535) { throw 'Port must be between 1 and 65535.' }
$env:PYTHONPATH = $repoPath + '\src;' + $repoPath
$env:PYTHONDONTWRITEBYTECODE = '1'
if (-not (Test-Path -LiteralPath $fixture)) {
    & $Python -m tools.create_studio_move_fixture --output $fixture --count 24
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the synthetic fixture.' }
}
$env:LIBRARY_MANAGER_CONFIG = Join-Path $fixture 'demo_config.json'
$env:LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE = '1'
$env:STUDIO_FIXTURE_OPERATIONS_ROOT = $fixture
$env:STUDIO_ENABLE_FIXTURE_PEOPLE = '1'
$env:STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS = '0'
& $Python -c "from library_manager.studio_people import migrate; from library_manager.studio_people_associations import migrate as migrate_links; migrate('fixture'); migrate_links('fixture')"
if ($LASTEXITCODE -ne 0) { throw 'The existing fixture could not be safely prepared; no reset was attempted.' }
Write-Host "Open http://127.0.0.1:$Port/studio?profile=fixture"
Write-Host "Fixture edits persist at $fixture. Press Ctrl+C to stop."
& $Python -m library_manager.tools.service --host 127.0.0.1 --port $Port
exit $LASTEXITCODE
