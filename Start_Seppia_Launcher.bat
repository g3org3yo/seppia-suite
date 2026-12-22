@echo off
setlocal
title Seppia Suite - Launcher
pushd "%~dp0"

echo ================================================================
echo   Seppia Suite - launcher + dashboard
echo   backend : http://127.0.0.1:8470
echo   folder  : %CD%
echo ================================================================
echo.

rem ---- pick an interpreter that really has fastapi/uvicorn/requests/psutil ----
rem NOTE: a plain "python" from PATH may be the Microsoft Store stub, which dies
rem silently when the server is spawned detached and leaves no trace in
rem logs\suite.log.
set "PY="
call :probe "%~dp0.venv\Scripts\python.exe"
for /d %%D in ("%LOCALAPPDATA%\hermes\tools\python-*") do call :probe "%%~fD\python.exe"
for /d %%A in ("%LOCALAPPDATA%\hermes\installs\*") do (
  for /d %%B in ("%%~fA\environments\*") do call :probe "%%~fB\venv\Scripts\python.exe"
)
if not defined PY (
  python -c "import fastapi, uvicorn, requests, psutil" >nul 2>&1 && set "PY=python"
)
if not defined PY (
  py -3 -c "import fastapi, uvicorn, requests, psutil" >nul 2>&1 && set "PY=py -3"
)
if not defined PY goto nopython

echo [ok] interpreter: %PY%

rem ---- start backend (detached), wait, open the dashboard, then close ----------
rem spawn_server.py shows live progress + the server's log lines while it starts,
rem opens http://127.0.0.1:8470/ in the default browser, then exits so this
rem window closes. On failure it returns 1 and we pause here with the log tail.
if not exist "logs" mkdir "logs"
if /i "%PY%"=="py -3" (
  py -3 spawn_server.py
) else (
  "%PY%" spawn_server.py
)
if errorlevel 1 goto failed
echo.
echo [ok] dashboard opened - closing this window.
"%SystemRoot%\System32\ping.exe" -n 2 127.0.0.1 >nul
popd & exit /b 0

:failed
echo.
echo [ERROR] backend did not start on http://127.0.0.1:8470/ .
echo         Last lines of logs\suite.console.log:
powershell -NoProfile -Command "if (Test-Path 'logs\suite.console.log') { Get-Content 'logs\suite.console.log' -Tail 25 }"
echo.
pause
popd & exit /b 1

:nopython
echo [ERROR] No Python interpreter with fastapi/uvicorn/requests/psutil found.
echo.
echo   Fix it once, inside this folder:
echo       py -3 -m venv .venv
echo       .venv\Scripts\python.exe -m pip install fastapi uvicorn requests psutil
echo.
echo   (or install Python 3.11+ from python.org and run the same two lines)
pause
popd & exit /b 1

rem ---- helper: use %1 if it exists and imports the dependencies ---------------
:probe
if defined PY exit /b 0
if not exist %1 exit /b 0
%1 -c "import fastapi, uvicorn, requests, psutil" >nul 2>&1
if errorlevel 1 (
  echo [warn] skipping %1 - missing fastapi/uvicorn/requests/psutil
  exit /b 0
)
set "PY=%~1"
exit /b 0
