$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    Write-Error "Python venv not found. Run: py -3.12 -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt"
}

$env:FLASK_HOST = "127.0.0.1"
$env:FLASK_PORT = "5053"
$env:FLASK_DEBUG = "0"

& $Python app.py
