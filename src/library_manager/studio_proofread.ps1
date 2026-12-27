# Explicit, transient desktop spellcheck. Read UTF-8 JSON through stdin.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$inputText = ([Console]::In.ReadToEnd() | ConvertFrom-Json).text
Add-Type -AssemblyName PresentationFramework
$editor = New-Object System.Windows.Controls.TextBox
$editor.Language = [System.Windows.Markup.XmlLanguage]::GetLanguage('en-US')
$editor.SpellCheck.IsEnabled = $true
$editor.Text = $inputText
$issues = @()
$position = 0
while ($position -lt $editor.Text.Length -and $issues.Count -lt 40) {
    $at = $editor.GetNextSpellingErrorCharacterIndex($position,[System.Windows.Documents.LogicalDirection]::Forward)
    if ($at -lt 0) { break }
    $start = $editor.GetSpellingErrorStart($at)
    $length = $editor.GetSpellingErrorLength($at)
    if ($length -lt 1) { break }
    $errorInfo = $editor.GetSpellingError($at)
    $issues += [PSCustomObject]@{
        word = $editor.Text.Substring($start,$length)
        start = $start
        length = $length
        suggestions = @($errorInfo.Suggestions | Select-Object -First 5)
    }
    $position = $start + $length
}
[PSCustomObject]@{issues = $issues} | ConvertTo-Json -Depth 4 -Compress
