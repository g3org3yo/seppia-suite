<#
    Seppia Suite - desktop shortcut
    --------------------------------
    A .bat file cannot carry an icon of its own, so this creates a shortcut
    ("Seppia Suite.lnk") that launches Start_Seppia_Launcher.bat and wears
    assets\seppia.ico as its icon.

    Usage (from the suite folder):
        powershell -ExecutionPolicy Bypass -File .\tools\create_shortcut.ps1
        powershell -ExecutionPolicy Bypass -File .\tools\create_shortcut.ps1 -StartMenu
        powershell -ExecutionPolicy Bypass -File .\tools\create_shortcut.ps1 -Remove

    Default place: the user's Desktop. -StartMenu adds a Start Menu entry.
    -Remove deletes the shortcuts this script created.
#>
[CmdletBinding()]
param(
    [switch]$StartMenu,
    [switch]$Remove,
    [string]$Name = "Seppia Suite"
)

$ErrorActionPreference = "Stop"
$root   = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$target = Join-Path $root "Start_Seppia_Launcher.bat"
$icon   = Join-Path $root "assets\seppia.ico"

Write-Host ""
Write-Host "Seppia Suite - shortcut" -ForegroundColor Cyan
Write-Host "=======================" -ForegroundColor Cyan
Write-Host ""

if (-not $Remove -and -not (Test-Path -LiteralPath $target)) {
    Write-Host "  [warn] Start_Seppia_Launcher.bat not found next to this folder: $root" -ForegroundColor Yellow
    exit 1
}
if (-not $Remove -and -not (Test-Path -LiteralPath $icon)) {
    Write-Host "  [warn] assets\seppia.ico not found - the shortcut would have no icon." -ForegroundColor Yellow
    $icon = ""
}

$places = @( [Environment]::GetFolderPath("Desktop") )
if ($StartMenu) { $places += [Environment]::GetFolderPath("Programs") }

$shell = New-Object -ComObject WScript.Shell
foreach ($dir in $places) {
    $lnk = Join-Path $dir "$Name.lnk"
    if ($Remove) {
        if (Test-Path -LiteralPath $lnk) { Remove-Item -LiteralPath $lnk -Force; Write-Host "  [ok] removed $lnk" -ForegroundColor Green }
        else { Write-Host "  [--] not there: $lnk" -ForegroundColor DarkGray }
        continue
    }
    $sc = $shell.CreateShortcut($lnk)
    $sc.TargetPath       = $target
    $sc.WorkingDirectory = $root
    $sc.Description      = "Seppia Suite - launcher + telemetry dashboard"
    if ($icon) { $sc.IconLocation = "$icon,0" }
    $sc.WindowStyle      = 7          # start the console minimised; the dashboard opens in the browser
    $sc.Save()
    Write-Host "  [ok] created $lnk" -ForegroundColor Green
}
Write-Host ""
Write-Host "Drag the shortcut to the taskbar to pin it." -ForegroundColor DarkGray
Write-Host ""
