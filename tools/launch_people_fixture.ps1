param([int]$Port = 8000, [string]$Python = 'G:\Programs\fifty_one_fifty\venvs\core\Scripts\python.exe', [string]$RunRoot = (Join-Path ([System.IO.Path]::GetTempPath()) ('studio_people_phase1_' + [guid]::NewGuid().ToString('N'))), [switch]$NoBrowser, [switch]$PrepareOnly)
$ErrorActionPreference = 'Stop'
$repoPath = Split-Path -Parent $PSScriptRoot
$runRoot = $RunRoot
$fixture = Join-Path $runRoot 'people_editor_demo'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw 'Core Python was not found; pass -Python with the existing environment.' }
if ($Port -lt 1 -or $Port -gt 65535) { throw 'Port must be between 1 and 65535.' }

New-Item -ItemType Directory -Force -Path $runRoot | Out-Null
$lockPath = Join-Path $runRoot 'people_editor_launcher.lock'
try {
    $launcherLock = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::Read)
} catch [System.IO.IOException] {
    # A second launcher may reuse only a positively identified, ready fixture.
    try {
        $existing = Get-Content -LiteralPath $lockPath -Raw | ConvertFrom-Json
        $existingPort = [int]$existing.port
        $existingId = [guid]::Parse([string]$existing.launch_id).ToString()
        if ($existingPort -lt 1 -or $existingPort -gt 65535) { throw 'Invalid port.' }
        $probe = Invoke-RestMethod -Uri "http://127.0.0.1:$existingPort/studio/fixture-ready" -TimeoutSec 2
        if ($probe.fixture -ne $true -or $probe.launch_id -ne $existingId) { throw 'Fixture identity mismatch.' }
    } catch { throw 'Another fixture launcher is running or starting, but its readiness could not be verified. Wait a moment and retry.' }
    try {
        $asset = Invoke-WebRequest -Uri "http://127.0.0.1:$existingPort/studio/assets/studio_saved_searches.js" -UseBasicParsing -TimeoutSec 3
        if ($asset.StatusCode -ne 200) { throw 'Attribute editor unavailable.' }
        $migration = Invoke-RestMethod -Uri "http://127.0.0.1:$existingPort/studio/person-attributes/migrate?profile=fixture" -Method Post -TimeoutSec 10
        if (-not $migration.ok -or -not $migration.data.ready) { throw 'Attribute migration unavailable.' }
        $savedMigration = Invoke-RestMethod -Uri "http://127.0.0.1:$existingPort/studio/saved-searches/migrate?profile=fixture" -Method Post -TimeoutSec 10
        if (-not $savedMigration.ok -or -not $savedMigration.data.ready) { throw 'Saved search migration unavailable.' }
    } catch { throw 'The running fixture could not prepare the attribute editor. Close its launcher window and relaunch; fixture edits will be preserved.' }
    $existingUrl = "http://127.0.0.1:$existingPort/studio?profile=fixture"
    Write-Host "The fixture is already running: $existingUrl"
    if (-not $NoBrowser -and -not $PrepareOnly) { Start-Process -FilePath $existingUrl | Out-Null }
    return
}
$launcherLock.SetLength(0)
function Test-FreePort([int]$Candidate) {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Candidate)
    try { $listener.Start(); return $true } catch { return $false } finally { $listener.Stop() }
}
$requestedPort = $Port
if (-not (Test-FreePort $Port)) {
    if ($PSBoundParameters.ContainsKey('Port')) { throw "Port $Port is already in use. Choose another port with -Port; no existing service was changed." }
    $found = $false
    foreach ($candidate in 8001..8099) { if (Test-FreePort $candidate) { $Port = $candidate; $found = $true; break } }
    if (-not $found) { throw 'Ports 8000 through 8099 are occupied. Close an unused service or specify a free -Port.' }
    Write-Host "Port $requestedPort is already in use; using $Port for this fixture."
}
$env:PYTHONPATH = $repoPath + '\src;' + $repoPath
$env:PYTHONDONTWRITEBYTECODE = '1'
if (-not (Test-Path -LiteralPath $fixture)) {
    & $Python -m tools.create_studio_move_fixture --output $fixture --count 24
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the synthetic fixture.' }
}
$env:LIBRARY_MANAGER_CONFIG = Join-Path $fixture 'demo_config.json'
$env:LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE = '1'
$env:STUDIO_FIXTURE_OPERATIONS_ROOT = $fixture
$env:STUDIO_PEOPLE_FIXTURE_AREA = $runRoot
$env:STUDIO_ENABLE_FIXTURE_PEOPLE = '1'
$env:STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS = '0'
& $Python -c "from library_manager.studio_people import migrate; from library_manager.studio_people_associations import migrate as migrate_links; from library_manager.studio_image_classification import migrate as migrate_class; from library_manager.studio_person_attributes import migrate as migrate_attributes; migrate('fixture'); migrate_links('fixture'); migrate_class('fixture'); migrate_attributes('fixture'); from library_manager.studio_saved_searches import migrate as migrate_saved; migrate_saved('fixture')"
if ($LASTEXITCODE -ne 0) { throw 'The existing fixture could not be safely prepared; no reset was attempted.' }
if ($PrepareOnly) { Write-Host "Synthetic Studio demonstration ready at $fixture"; $launcherLock.Dispose(); return }
$env:STUDIO_FIXTURE_LAUNCH_ID = [guid]::NewGuid().ToString()
$env:STUDIO_FIXTURE_PARENT_PID = [string]$PID
$runId = $env:STUDIO_FIXTURE_LAUNCH_ID
$stdout = Join-Path $runRoot "launcher-$runId.out.log"
$stderr = Join-Path $runRoot "launcher-$runId.err.log"
$url = "http://127.0.0.1:$Port/studio?profile=fixture"
$process = $null
try {
    $process = Start-Process -FilePath $Python -ArgumentList @('-m','library_manager.tools.service','--studio-fixture','--host','127.0.0.1','--port',"$Port") -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    $ready = $false
    while ([DateTime]::UtcNow -lt $deadline) {
        $process.Refresh()
        if ($process.HasExited) { break }
        try {
            $probe = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/studio/fixture-ready" -TimeoutSec 2
            if ($probe.fixture -eq $true -and $probe.launch_id -eq $runId) { $ready = $true; break }
        } catch { }
        Start-Sleep -Milliseconds 250
    }
    if (-not $ready) { throw "Fixture server failed to become ready. Check $stderr" }
    $record = @{port=$Port; launch_id=$runId} | ConvertTo-Json -Compress
    $recordBytes = [System.Text.Encoding]::UTF8.GetBytes($record)
    $launcherLock.SetLength(0); $launcherLock.Write($recordBytes, 0, $recordBytes.Length); $launcherLock.Flush($true)
    Write-Host "Fixture ready: $url"
    Write-Host "Edits persist at $fixture. Keep this window open; press Ctrl+C or close it to stop this instance."
    Write-Host "Server logs: $stdout and $stderr"
    if (-not $NoBrowser) {
        try { Start-Process -FilePath $url | Out-Null; Write-Host 'Opened the fixture in your default browser.' }
        catch { Write-Warning "Could not open the browser automatically. Open $url manually." }
    }
    while (-not $process.HasExited) { Start-Sleep -Seconds 1; $process.Refresh() }
    if ($process.ExitCode -ne 0) { throw "Fixture server stopped unexpectedly. Check $stderr" }
} finally {
    if ($null -ne $process) {
        $process.Refresh()
        if (-not $process.HasExited) { & taskkill.exe /PID $process.Id /T /F 2>$null | Out-Null }
    }
    if ($null -ne $launcherLock) { $launcherLock.Dispose() }
}
