$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    Write-Host 'Ambiente virtuale .venv non trovato in questa cartella.' -ForegroundColor Yellow
    Write-Host ''
    Write-Host 'Crea .venv con Python 3.12 e installa le dipendenze prima di avviare:' -ForegroundColor Cyan
    Write-Host '  Con uv (consigliato):'
    Write-Host '    uv venv --python 3.12 .venv'
    Write-Host '    uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt'
    Write-Host ''
    Write-Host '  Oppure con py launcher (Python 3.12):'
    Write-Host '    py -3.12 -m venv .venv'
    Write-Host '    .\.venv\Scripts\python.exe -m pip install -r requirements.txt'
    Write-Host ''
    Write-Host 'Poi rilancia: powershell -ExecutionPolicy Bypass -File .\start.ps1'
    exit 1
}

& $venvPython app.py
exit $LASTEXITCODE
