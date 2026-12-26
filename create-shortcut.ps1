param(
    [string]$ShortcutName = "Antigravity Live Telemetry",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8765,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$repoDir = $PSScriptRoot
$launchScript = Join-Path $repoDir "launch.ps1"
$iconPath = Join-Path $repoDir "assets\app.ico"
$desktopDir = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktopDir "$ShortcutName.lnk"

if ((Test-Path $lnkPath) -and -not $Force) {
    Write-Host "Shortcut already exists: $lnkPath (use -Force to overwrite)" -ForegroundColor Yellow
    exit 0
}

$wsh = New-Object -ComObject WScript.Shell
$sc = $wsh.CreateShortcut($lnkPath)
$sc.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$sc.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Minimized -File `"$launchScript`" -BindHost $BindHost -Port $Port"
$sc.WorkingDirectory = $repoDir
$sc.Description = "Start Antigravity Live Telemetry server and open http://${BindHost}:${Port}"
if (Test-Path $iconPath) {
    $sc.IconLocation = "$iconPath,0"
}
$sc.Save()

Write-Host "Created Desktop shortcut: $lnkPath" -ForegroundColor Green
