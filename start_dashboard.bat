@echo off
setlocal
cd /d "%~dp0"

echo Stopping any existing dashboard.py process...
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"name='python.exe'\" | Where-Object { $_.CommandLine -like '*dashboard.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1

echo Starting MKTMKR dashboard...
start "MKTMKR Dashboard" ".venv\Scripts\python.exe" dashboard.py

echo Waiting for server to come up...
:waitloop
powershell -NoProfile -Command "try { (Invoke-WebRequest -Uri http://127.0.0.1:8000/ -UseBasicParsing -TimeoutSec 1).StatusCode } catch { 0 }" | findstr "200" >nul
if errorlevel 1 (
    timeout /t 1 /nobreak >nul
    goto waitloop
)

echo Dashboard is up - opening browser.
start "" "http://127.0.0.1:8000/"
