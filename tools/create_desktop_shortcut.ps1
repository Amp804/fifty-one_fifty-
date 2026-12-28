param([string]$OutputDirectory)
$ErrorActionPreference = 'Stop'
trap { Write-Host ('Shortcut creation failed: ' + $_.Exception.Message) -ForegroundColor Red; exit 1 }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$target = Join-Path $repo 'Launch_5150.bat'
$icon = Join-Path $repo 'assets\5150_studio.ico'
if (-not (Test-Path -LiteralPath $icon -PathType Leaf)) { throw 'The 5150 Studio icon is missing from this checkout.' }
$desktop = if ($OutputDirectory) { $OutputDirectory } else { [Environment]::GetFolderPath('DesktopDirectory') }
if (-not $desktop) { throw 'Windows did not provide a Desktop folder.' }
if (-not (Test-Path -LiteralPath $desktop -PathType Container)) { throw 'Shortcut destination folder is unavailable.' }
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $desktop '5150 Studio.lnk'))
$shortcut.TargetPath = $target
$shortcut.Arguments = 'demo'
$shortcut.WorkingDirectory = $repo
$shortcut.IconLocation = $icon
$shortcut.Description = 'Open the synthetic 5150 Studio demonstration'
$shortcut.Save()
Write-Host "Created: $(Join-Path $desktop '5150 Studio.lnk')"
