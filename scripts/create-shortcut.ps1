# Desktop par JARVIS shortcut banao — double-click se Electron app khulega.
$root = Split-Path -Parent $PSScriptRoot
$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "JARVIS.lnk"
$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut($lnkPath)
$lnk.TargetPath = Join-Path $root "run-app.bat"
$lnk.WorkingDirectory = $root
$lnk.Description = "J.A.R.V.I.S. Mark-01 desktop app"
$icon = Join-Path $root "web\public\favicon.ico"
if (Test-Path $icon) { $lnk.IconLocation = $icon }
$lnk.Save()
Write-Host "Shortcut ban gaya: $lnkPath"
Write-Host "Ab Desktop par JARVIS par double-click karo."
