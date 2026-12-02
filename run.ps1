# Quick start without building anything.
Set-Location -Path $PSScriptRoot
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (Test-Path $venvPy) {
    & $venvPy -m nternal @args
} else {
    & python -m nternal @args
}
