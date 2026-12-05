$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RootDir

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Creating Python virtual environment (.venv)..." -ForegroundColor Cyan
    python -m venv .venv
}

$PythonExe = Join-Path $RootDir ".venv\Scripts\python.exe"

Write-Host "Checking dependencies..." -ForegroundColor Cyan
& $PythonExe -m pip install --upgrade pip --quiet
& $PythonExe -m pip install -r requirements.txt --quiet

if (-not (Test-Path ".env") -and (Test-Path ".env.example")) {
    Copy-Item ".env.example" ".env"
}

Write-Host "Starting ClearWire on http://localhost:8000 ..." -ForegroundColor Green
& $PythonExe -m uvicorn app.main:app --host 0.0.0.0 --port 8000
