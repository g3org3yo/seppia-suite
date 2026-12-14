<#
    Seppia Suite - setup / doctor
    -----------------------------
    Finds the official seppia engine, prepares a local .venv with the backend
    dependencies, and (optionally) records where the engine lives.

    Usage (from this folder):
        powershell -ExecutionPolicy Bypass -File .\setup.ps1
        powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SetHome "D:\seppia"
        powershell -ExecutionPolicy Bypass -File .\setup.ps1 -CheckOnly
        powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Shortcut     # + desktop shortcut with the icon

    Nothing is written outside this folder except the `seppia_home` /
    `models_root` keys inside config\launcher_config.json.
#>
[CmdletBinding()]
param(
    [string]$SetHome = "",
    [string]$SetModels = "",
    [switch]$CheckOnly,
    [switch]$Shortcut,
    [switch]$SkipVenv
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$configPath = Join-Path $root "config\launcher_config.json"

function Write-Step($text) { Write-Host "  $text" }
function Write-Ok($text)   { Write-Host "  [ok] $text" -ForegroundColor Green }
function Write-Warn2($text){ Write-Host "  [warn] $text" -ForegroundColor Yellow }

Write-Host ""
Write-Host "Seppia Suite - setup" -ForegroundColor Cyan
Write-Host "====================" -ForegroundColor Cyan
Write-Host ""

# ---------------------------------------------------------------- config helpers
function Read-Config {
    if (-not (Test-Path $configPath)) { return $null }
    try { return Get-Content -Raw -Path $configPath | ConvertFrom-Json } catch { return $null }
}

function Set-ConfigKey([string]$key, [string]$value) {
    $cfg = Read-Config
    if ($null -eq $cfg) {
        Write-Warn2 "no config yet - start the launcher once, then re-run with -SetHome"
        return $false
    }
    if ($cfg.PSObject.Properties.Name -contains $key) { $cfg.$key = $value }
    else { $cfg | Add-Member -NotePropertyName $key -NotePropertyValue $value }
    $cfg | ConvertTo-Json -Depth 20 | Set-Content -Path $configPath -Encoding UTF8
    Write-Ok "config.$key = $value"
    return $true
}

$cfg = Read-Config

# ---------------------------------------------------------------- 1. engine
$candidates = New-Object System.Collections.ArrayList

if ($SetHome) {
    [void]$candidates.Add(@{ Path = (Join-Path $SetHome "win\bin\seppia.exe"); Source = "argument -SetHome" })
    [void]$candidates.Add(@{ Path = (Join-Path $SetHome "bin\seppia");         Source = "argument -SetHome (linux)" })
}
if ($env:SEPPIA_ENGINE_EXE) { [void]$candidates.Add(@{ Path = $env:SEPPIA_ENGINE_EXE; Source = "env SEPPIA_ENGINE_EXE" }) }
if ($env:SEPPIA_HOME) {
    [void]$candidates.Add(@{ Path = (Join-Path $env:SEPPIA_HOME "win\bin\seppia.exe"); Source = "env SEPPIA_HOME" })
    [void]$candidates.Add(@{ Path = (Join-Path $env:SEPPIA_HOME "bin\seppia");         Source = "env SEPPIA_HOME (linux)" })
}
if ($cfg) {
    foreach ($p in @($cfg.PSObject.Properties)) {
        if ($p.Name -eq "engine_exe" -and $p.Value) { [void]$candidates.Add(@{ Path = $p.Value; Source = "config engine_exe" }) }
        if ($p.Name -eq "seppia_home" -and $p.Value) {
            [void]$candidates.Add(@{ Path = (Join-Path $p.Value "win\bin\seppia.exe"); Source = "config seppia_home" })
            [void]$candidates.Add(@{ Path = (Join-Path $p.Value "bin\seppia");         Source = "config seppia_home (linux)" })
        }
    }
}
[void]$candidates.Add(@{ Path = (Join-Path (Split-Path $root -Parent) "win\bin\seppia.exe"); Source = "folder next to the suite" })
[void]$candidates.Add(@{ Path = (Join-Path (Split-Path $root -Parent) "bin\seppia");         Source = "folder next to the suite (linux)" })
[void]$candidates.Add(@{ Path = (Join-Path (Split-Path (Split-Path $root -Parent) -Parent) "seppia\win\bin\seppia.exe"); Source = "parent folder" })

$engine = $null
foreach ($c in $candidates) {
    if ($c.Path -and (Test-Path -LiteralPath $c.Path)) { $engine = $c; break }
}

Write-Host "1. official seppia engine" -ForegroundColor Cyan
if ($engine) {
    Write-Ok "found: $($engine.Path)"
    Write-Step "via : $($engine.Source)"
    try {
        $ver = & $engine.Path --version 2>&1 | Select-Object -First 1
        Write-Ok "version: $ver"
    } catch {
        Write-Warn2 "could not run --version: $($_.Exception.Message)"
    }
} else {
    Write-Warn2 "no engine found."
    Write-Step "Download the official release (seppia-windows-x86_64-*.zip), verify it against"
    Write-Step "SHA256SUMS.txt, extract it anywhere, then either drop this folder inside it:"
    Write-Step "    <install>\seppia_custom_suite\"
    Write-Step "or record the location once:"
    Write-Step "    powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SetHome `"D:\seppia`""
}

# ---------------------------------------------------------------- 2. models
Write-Host ""
Write-Host "2. model files (*.gguf)" -ForegroundColor Cyan
if ($SetModels) { [void](Set-ConfigKey "models_root" $SetModels); $cfg = Read-Config }
$modelsRoot = $null
if ($cfg -and $cfg.PSObject.Properties.Name -contains "models_root" -and $cfg.models_root) { $modelsRoot = $cfg.models_root }
elseif ($env:SEPPIA_MODELS) { $modelsRoot = $env:SEPPIA_MODELS }
elseif ($engine) {
    $binDir   = Split-Path $engine.Path -Parent                 # <install>\win\bin
    $install  = Split-Path (Split-Path $binDir -Parent) -Parent # <install>
    $projects = Split-Path $install -Parent
    foreach ($maybe in @((Join-Path $projects "Models"),   # <projects>\Models next to the install
                         (Join-Path $install "Models"),     # inside the install
                         (Join-Path $root "models"),        # inside the suite
                         (Join-Path $env:USERPROFILE "Models"))) {
        if (Test-Path -LiteralPath $maybe) { $modelsRoot = (Resolve-Path -LiteralPath $maybe).Path; break }
    }
}
if ($modelsRoot -and (Test-Path -LiteralPath $modelsRoot)) {
    $ggufs = @(Get-ChildItem -Path $modelsRoot -Filter *.gguf -Recurse -ErrorAction SilentlyContinue)
    Write-Ok "models root: $modelsRoot  ($($ggufs.Count) .gguf file(s))"
    if ($ggufs.Count -eq 0) { Write-Warn2 "no .gguf found there - pass -SetModels `"D:\models`"" }
} else {
    Write-Warn2 "no models root found - pass -SetModels `"D:\models`" (the dashboard also reports it)"
}

# ---------------------------------------------------------------- 3. venv
Write-Host ""
Write-Host "3. python environment" -ForegroundColor Cyan
$venvPy = Join-Path $root ".venv\Scripts\python.exe"

function Test-Deps([string]$exe, [string[]]$pre) {
    try { & $exe @pre -c "import fastapi, uvicorn, requests, psutil" 2>&1 | Out-Null; return ($LASTEXITCODE -eq 0) }
    catch { return $false }
}

if (Test-Path $venvPy) {
    if (Test-Deps $venvPy @()) { Write-Ok ".venv ready: $venvPy" } else { Write-Warn2 ".venv exists but is missing dependencies" }
} else {
    Write-Step ".venv not found"
}

if (-not $SkipVenv -and -not (Test-Path $venvPy)) {
    $base = $null
    foreach ($c in @(@{exe="py";pre=@("-3")}, @{exe="python";pre=@()} )) {
        if (Get-Command $c.exe -ErrorAction SilentlyContinue) {
            try { & $c.exe @($c.pre) -c "import sys; assert sys.version_info >= (3,10)" 2>&1 | Out-Null
                  if ($LASTEXITCODE -eq 0) { $base = $c; break } } catch { }
        }
    }
    if (-not $base) {
        Write-Warn2 "no usable Python 3.10+ found. Install Python from python.org, then re-run this script."
    } else {
        Write-Step "creating .venv with: $($base.exe) $($base.pre -join ' ')"
        & $base.exe @($base.pre) -m venv (Join-Path $root ".venv")
        if ($LASTEXITCODE -eq 0 -and (Test-Path $venvPy)) {
            & $venvPy -m pip install --disable-pip-version-check -q --upgrade pip
            & $venvPy -m pip install --disable-pip-version-check -q fastapi uvicorn requests psutil
            if (Test-Deps $venvPy @()) { Write-Ok ".venv created with fastapi/uvicorn/requests/psutil" }
            else { Write-Warn2 "pip install failed - run: .venv\Scripts\python.exe -m pip install fastapi uvicorn requests psutil" }
        } else {
            Write-Warn2 "venv creation failed"
        }
    }
}

# ---------------------------------------------------------------- 4. record home
if ($SetHome) {
    Write-Host ""
    Write-Host "4. recording the engine location in config" -ForegroundColor Cyan
    if (Test-Path (Join-Path $SetHome "win\bin\seppia.exe")) { [void](Set-ConfigKey "seppia_home" $SetHome) }
    elseif (Test-Path (Join-Path $SetHome "bin\seppia"))     { [void](Set-ConfigKey "seppia_home" $SetHome) }
    else { Write-Warn2 "$SetHome does not look like a seppia install (no win\bin\seppia.exe or bin\seppia)" }
}

# ---------------------------------------------------------------- summary
Write-Host ""
Write-Host "Summary" -ForegroundColor Cyan
Write-Host "-------" -ForegroundColor Cyan
$engineTxt = if ($engine) { $engine.Path } else { "NOT FOUND" }
$modelsTxt = if ($modelsRoot) { $modelsRoot } else { "NOT FOUND" }
Write-Step "engine : $engineTxt"
Write-Step "models : $modelsTxt"
Write-Step "venv   : $(if (Test-Path $venvPy) { $venvPy } else { 'MISSING' })"
Write-Host ""
if ($engine -and (Test-Path $venvPy)) {
    Write-Host "Ready. Start it with: Start_Seppia_Launcher.bat" -ForegroundColor Green
} else {
    Write-Host "Not ready yet - fix the lines marked [warn] above." -ForegroundColor Yellow
}
Write-Host ""
if ($Shortcut) {
    $sc = Join-Path $root "tools\create_shortcut.ps1"
    if (Test-Path -LiteralPath $sc) { & $sc }
    else { Write-Warn2 "tools\create_shortcut.ps1 is missing" }
}
if ($CheckOnly) { exit 0 }
