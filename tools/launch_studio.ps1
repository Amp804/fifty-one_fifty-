param(
    [int]$Port = 8000,
    [string]$Python = $env:FIFTY_ONE_FIFTY_PYTHON
)
$ErrorActionPreference = 'Stop'
$repoPath = Split-Path -Parent $PSScriptRoot
if (-not $Python) {
    $Python = Join-Path (Split-Path -Parent $repoPath) 'fifty_one_fifty\venvs\core\Scripts\python.exe'
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Set FIFTY_ONE_FIFTY_PYTHON or pass -Python with the existing core Python executable. This launcher installs no packages.'
}
if ($Port -lt 1 -or $Port -gt 65535) { throw 'Port must be between 1 and 65535.' }
$env:PYTHONPATH = Join-Path $repoPath 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
$programs = Split-Path -Parent $repoPath
if (-not $env:STUDIO_MODEL_PYTHON) {
    $modelPython = Join-Path $programs 'fiftyone\venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $modelPython) { $env:STUDIO_MODEL_PYTHON = $modelPython }
}
if (-not $env:STUDIO_MODEL_CACHE) { $env:STUDIO_MODEL_CACHE = Join-Path $programs 'hf_cache' }
Remove-Item Env:LIBRARY_MANAGER_ENABLE_FIXTURE_UUID_PREVIEW_API -ErrorAction SilentlyContinue
Write-Host "Open http://127.0.0.1:$Port/studio in your browser, or connect the FiftyOne panel to port $Port."
Write-Host 'Read-only local service. Ctrl+C stops it.'
& $Python -B -m library_manager.tools.service --host 127.0.0.1 --port $Port
exit $LASTEXITCODE
