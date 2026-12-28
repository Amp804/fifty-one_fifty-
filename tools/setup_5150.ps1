param()
$ErrorActionPreference = 'Stop'
trap { Write-Host ('Setup failed: ' + $_.Exception.Message) -ForegroundColor Red; exit 1 }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$venv = Join-Path $repo '.venv\Scripts\python.exe'
$homePath = if ($env:FIFTYONEFIFTY_HOME) { $env:FIFTYONEFIFTY_HOME } elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'FiftyOneFifty' } else { throw 'LOCALAPPDATA is missing. Set FIFTYONEFIFTY_HOME to a writable folder.' }
$demoArea = Join-Path $homePath 'demonstrations'

if (-not (Test-Path -LiteralPath $venv -PathType Leaf)) {
    $python = $null
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $candidate = & py -3.11 -c 'import sys; print(sys.executable)' 2>$null
        if ($LASTEXITCODE -eq 0) { $python = [string]$candidate }
    }
    if (-not $python -and (Get-Command python -ErrorAction SilentlyContinue)) {
        $candidate = & python -c 'import sys; print(sys.executable)' 2>$null
        if ($LASTEXITCODE -eq 0) { $python = [string]$candidate }
    }
    if (-not $python) { throw 'Python 3.11 is required. Install the Windows Python 3.11 release from python.org, including pip and venv, then rerun Setup_5150.bat.' }
    & $python -c 'import sys; assert sys.version_info[:2] == (3, 11), "Python 3.11 is required"'
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 is required. Install it from python.org and rerun setup.' }
    Write-Host 'Creating a private Python environment...'
    & $python -m venv (Join-Path $repo '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Could not create .venv. Check free space and Python venv support.' }
}
& $venv -c 'import sys; assert sys.version_info[:2] == (3, 11)'
if ($LASTEXITCODE -ne 0) { throw 'The existing .venv is not Python 3.11. Move it aside manually and rerun setup.' }
Write-Host 'Installing core Studio dependencies (no AI or GPU packages)...'
& $venv -m pip install --disable-pip-version-check -e $repo
if ($LASTEXITCODE -ne 0) { throw 'Core dependency installation failed. Check network access and the pip error above.' }
& $venv -c 'import fastapi, uvicorn, numpy, PIL, library_manager'
if ($LASTEXITCODE -ne 0) { throw 'A core dependency could not be imported. Check the installation output above.' }
Write-Host 'Core dependencies verified.'
New-Item -ItemType Directory -Force -Path $demoArea | Out-Null
& (Join-Path $PSScriptRoot 'launch_people_fixture.ps1') -Python $venv -RunRoot $demoArea -PrepareOnly
if ($LASTEXITCODE -ne 0) { throw 'Synthetic demonstration initialization failed.' }
Write-Host "Demonstration data: $(Join-Path $demoArea 'people_editor_demo')"
Write-Host 'Real-library setup is optional and must be selected explicitly from Launch_5150.bat.'
