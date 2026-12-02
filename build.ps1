# Build Nternal on Windows 10/11/12. No admin rights required.
#
#   .\build.ps1                 create .venv, run tests, write bin\nternal.cmd
#   .\build.ps1 -Bundle         build dist\nternal.exe with PyInstaller
#   .\build.ps1 -Clean          remove build artefacts first
#   .\build.ps1 -NoTests        skip the test suite
#
param(
    [switch]$Bundle,
    [switch]$Clean,
    [switch]$NoTests
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Say($msg)  { Write-Host "> $msg" -ForegroundColor Cyan }
function Ok($msg)   { Write-Host "OK $msg" -ForegroundColor Green }
function Warn($msg) { Write-Host "! $msg" -ForegroundColor Yellow }
function Fail($msg) { Write-Host "X $msg" -ForegroundColor Red; exit 1 }

if ($Clean) {
    Say "Cleaning build artefacts"
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue .venv, build, dist, bin\nternal.cmd
    Get-ChildItem -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
    Get-ChildItem -Filter *.spec | Remove-Item -Force
}

# --- locate Python ----------------------------------------------------------
$Python = $null
foreach ($candidate in @("py", "python", "python3")) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) { $Python = $candidate; break }
}
if (-not $Python) { Fail "Python 3.9+ was not found. Install it from python.org (no admin needed: 'Install for me only')." }

$versionArgs = if ($Python -eq "py") { @("-3", "--version") } else { @("--version") }
$versionText = (& $Python @versionArgs) 2>&1
if ($versionText -notmatch "3\.(\d+)") { Fail "Could not determine the Python version." }
if ([int]$Matches[1] -lt 9) { Fail "Python 3.9 or newer is required (found $versionText)." }
Ok "Python: $versionText"

# --- virtualenv -------------------------------------------------------------
$RunPy = $null
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Say "Creating .venv"
    $venvArgs = if ($Python -eq "py") { @("-3", "-m", "venv", ".venv") } else { @("-m", "venv", ".venv") }
    try {
        & $Python @venvArgs | Out-Null
    } catch {
        Warn "Could not create a virtualenv. Using the system Python (no third-party packages needed)."
    }
}
if (Test-Path $venvPy) {
    $RunPy = $venvPy
} elseif ($Python -eq "py") {
    $RunPy = "py"
} else {
    $RunPy = $Python
}
Ok "Using: $RunPy"

# --- icon, syntax, tests ----------------------------------------------------
Say "Generating icon assets"
& $RunPy scripts\make_icon.py
if ($LASTEXITCODE -ne 0) { Fail "Icon generation failed." }

& $RunPy -m compileall -q nternal tests scripts
if ($LASTEXITCODE -ne 0) { Fail "Python sources do not compile." }
Ok "Python sources compile"

if (-not $NoTests) {
    Say "Running tests"
    & $RunPy -m unittest discover -s tests -q
    if ($LASTEXITCODE -ne 0) { Fail "Tests failed." }
    Ok "Tests passed"
}

# --- launcher ---------------------------------------------------------------
New-Item -ItemType Directory -Force -Path bin | Out-Null
$launcherBin = @'
@echo off
setlocal
set "ROOT=%~dp0.."
set "PYTHONPATH=%ROOT%;%PYTHONPATH%"
if exist "%ROOT%\.venv\Scripts\python.exe" (
  "%ROOT%\.venv\Scripts\python.exe" -m nternal %*
) else (
  python -m nternal %*
)
'@
$launcherRoot = @'
@echo off
setlocal
set "ROOT=%~dp0"
set "PYTHONPATH=%ROOT%;%PYTHONPATH%"
if exist "%ROOT%.venv\Scripts\python.exe" (
  "%ROOT%.venv\Scripts\python.exe" -m nternal %*
) else (
  python -m nternal %*
)
'@
Set-Content -Path "bin\nternal.cmd" -Value $launcherBin -Encoding ascii
Set-Content -Path "nternal.cmd" -Value $launcherRoot -Encoding ascii
Ok "Launchers: bin\nternal.cmd and .\nternal.cmd"

# --- optional single-file exe ----------------------------------------------
if ($Bundle) {
    Say "Building single-file executable with PyInstaller"
    $hasPyInstaller = $false
    try { & $RunPy -c "import PyInstaller" 2>$null; $hasPyInstaller = ($LASTEXITCODE -eq 0) } catch { $hasPyInstaller = $false }
    if (-not $hasPyInstaller) {
        Say "Installing PyInstaller"
        & $RunPy -m pip install --quiet --disable-pip-version-check pyinstaller
        if ($LASTEXITCODE -ne 0) { Fail "PyInstaller could not be installed (network needed the first time)." }
    }
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue build, dist
    & $RunPy -m PyInstaller `
        --noconfirm --clean --onefile `
        --name nternal `
        --paths . `
        --add-data "nternal/web;nternal/web" `
        --windowed `
        --icon "nternal\web\icon.ico" `
        scripts\entry.py
    if ($LASTEXITCODE -ne 0) { Fail "PyInstaller build failed." }
    Ok "Built dist\nternal.exe"
}

Write-Host ""
Write-Host "  Build complete." -ForegroundColor Green
Write-Host ""
Write-Host "    .\nternal.cmd                 start the dashboard"
Write-Host "    .\nternal.cmd --no-tray       run headless"
Write-Host "    .\nternal.cmd scan            inspect ports and conflicts"
Write-Host "    .\nternal.cmd doctor          check the environment"
Write-Host ""
Write-Host "  The dashboard listens on http://127.0.0.1:8787/ and needs no admin rights."
Write-Host ""
