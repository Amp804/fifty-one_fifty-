param(
    [ValidateSet("production", "fixture")]
    [string]$Profile = "production",

    [ValidateRange(1, 65535)]
    [int]$Port = 8001,

    [string[]]$AllowOrigin = @("http://localhost:8080"),

    [switch]$PrintCommand
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$repositoryRoot = Split-Path -Parent $PSScriptRoot
$sourceRoot = Join-Path $repositoryRoot "src"

function Resolve-LibraryManagerPython {
    if ($env:LIBRARY_MANAGER_PYTHON) {
        if (-not (Test-Path -LiteralPath $env:LIBRARY_MANAGER_PYTHON -PathType Leaf)) {
            throw "LIBRARY_MANAGER_PYTHON does not identify an existing executable file."
        }
        return [pscustomobject]@{ Command = $env:LIBRARY_MANAGER_PYTHON; Prefix = @() }
    }

    $repositoryPython = Join-Path $repositoryRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $repositoryPython -PathType Leaf) {
        return [pscustomobject]@{ Command = $repositoryPython; Prefix = @() }
    }

    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        return [pscustomobject]@{ Command = $pyLauncher.Source; Prefix = @("-3.11") }
    }

    $python = Get-Command "python" -ErrorAction SilentlyContinue
    if ($python) {
        return [pscustomobject]@{ Command = $python.Source; Prefix = @() }
    }

    throw "Python 3.11 was not found. Set LIBRARY_MANAGER_PYTHON to a Python 3.11 executable."
}

function Assert-LocalOrigin([string]$Origin) {
    if (-not $Origin -or $Origin -eq "*") {
        throw "CORS origins must be explicit localhost HTTP(S) origins."
    }
    $parsed = $null
    if (-not [Uri]::TryCreate($Origin, [UriKind]::Absolute, [ref]$parsed)) {
        throw "CORS origins must be explicit localhost HTTP(S) origins."
    }
    if ($parsed.Scheme -notin @("http", "https") -or $parsed.Host -notin @("localhost", "127.0.0.1", "::1")) {
        throw "CORS origins must be explicit localhost HTTP(S) origins."
    }
    if ($parsed.UserInfo -or $parsed.Query -or $parsed.Fragment -or $parsed.AbsolutePath -ne "/") {
        throw "CORS origins must be origins without credentials, paths, queries, or fragments."
    }
}

foreach ($origin in $AllowOrigin) {
    Assert-LocalOrigin $origin
}

$python = Resolve-LibraryManagerPython
$pythonPathParts = @($sourceRoot)
if ($env:PYTHONPATH) {
    $pythonPathParts += $env:PYTHONPATH
}
$env:PYTHONPATH = $pythonPathParts -join [IO.Path]::PathSeparator

$version = (& $python.Command @($python.Prefix) --version 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $version -notmatch '^Python 3\.(\d+)(?:\.|$)' -or [int]$Matches[1] -lt 10) {
    throw "The selected interpreter must be a compatible Python 3.10 or newer runtime. Set LIBRARY_MANAGER_PYTHON explicitly if needed."
}

& $python.Command @($python.Prefix) -c "import fastapi, uvicorn, library_manager.llm_tool_app" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "The selected Python cannot import the LLM tool server dependencies. No installation was attempted."
}

$serverArguments = @(
    $python.Prefix
    "-m"
    "library_manager.llm_tool_app"
    "--profile"
    $Profile
    "--host"
    "127.0.0.1"
    "--port"
    $Port.ToString()
)
foreach ($origin in $AllowOrigin) {
    $serverArguments += @("--allow-origin", $origin)
}

Write-Host "Library Manager read-only LLM search tool"
Write-Host "Server URL: http://127.0.0.1:$Port"
Write-Host "Stop: press Ctrl+C in this terminal."
Write-Host "Python: $($python.Command)"

if ($PrintCommand) {
    Write-Host "Print-only mode; the server was not started."
    Write-Host ("Command arguments: " + ($serverArguments -join " "))
    exit 0
}

& $python.Command @serverArguments
exit $LASTEXITCODE
