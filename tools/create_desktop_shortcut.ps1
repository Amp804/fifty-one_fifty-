param([string]$OutputDirectory)
$ErrorActionPreference = 'Stop'
trap { Write-Host ('Shortcut creation failed: ' + $_.Exception.Message) -ForegroundColor Red; exit 1 }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$realTarget = Join-Path $repo 'Launch_5150_Real.bat'
$demoTarget = Join-Path $repo 'Launch_5150.bat'
$ownerDemoTarget = Join-Path $repo 'Launch_5150_Demo.bat'
$ownerPython = 'G:\Programs\fifty_one_fifty\venvs\core\Scripts\python.exe'
$ownerWorkspace = 'G:\Programs\fifty_one_fifty\organization\studio\active.txt'
$hasOwnerWorkspace = (Test-Path -LiteralPath $ownerPython -PathType Leaf) -and (Test-Path -LiteralPath $ownerWorkspace -PathType Leaf)
$icon = Join-Path $repo 'assets\5150_studio.ico'
if (-not (Test-Path -LiteralPath $icon -PathType Leaf)) { throw 'The 5150 Studio icon is missing from this checkout.' }
if (-not (Test-Path -LiteralPath $realTarget -PathType Leaf)) { throw 'The real Studio launcher is missing from this checkout.' }
$desktop = if ($OutputDirectory) { $OutputDirectory } else { [Environment]::GetFolderPath('DesktopDirectory') }
if (-not $desktop) { throw 'Windows did not provide a Desktop folder.' }
if (-not (Test-Path -LiteralPath $desktop -PathType Container)) { throw 'Shortcut destination folder is unavailable.' }
$shell = New-Object -ComObject WScript.Shell
$realPath = Join-Path $desktop '5150 Studio.lnk'
$demoPath = Join-Path $desktop '5150 Studio - Demo.lnk'
foreach ($path in @($realPath, $demoPath)) {
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        $existing = $shell.CreateShortcut($path)
        if ([System.IO.Path]::GetFileName($existing.TargetPath) -notin @('Launch_5150.bat','Launch_5150_Demo.bat','Launch_5150_Real.bat')) {
            throw "An unrelated shortcut already uses $path. It was not changed."
        }
    }
}
$demo = $shell.CreateShortcut($demoPath)
$demo.TargetPath = if ($hasOwnerWorkspace) { $ownerDemoTarget } else { $demoTarget }
$demo.Arguments = if ($hasOwnerWorkspace) { '' } else { 'demo' }
$demo.WorkingDirectory = $repo
$demo.IconLocation = $icon
$demo.Description = 'Open the synthetic 5150 Studio demonstration'
$demo.Save()

Write-Host "Created: $demoPath"
if ($hasOwnerWorkspace) {
    $real = $shell.CreateShortcut($realPath)
    $real.TargetPath = $realTarget
    $real.Arguments = ''
    $real.WorkingDirectory = $repo
    $real.IconLocation = $icon
    $real.Description = 'Open the existing read-only catalog and organizational Studio workspace'
    $real.Save()
    Write-Host "Created: $realPath"
} else {
    Write-Host 'Owner workspace not found; only the portable demonstration shortcut was created.'
}
