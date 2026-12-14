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

rem ---- already running? -------------------------------------------------------
curl -s -m 2 http://127.0.0.1:8470/api/state >nul 2>&1
if not errorlevel 1 (
  echo [info] Seppia Suite already running - opening dashboard.
  start "" "http://127.0.0.1:8470/"
  popd & exit /b 0
)

rem ---- pick an interpreter that really has fastapi/uvicorn/requests/psutil ----
rem NOTE: a plain "python" from PATH may be the Microsoft Store stub, which dies
rem silently inside "start /min" and leaves no trace in logs\suite.log.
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

rem ---- start backend detached, then wait for it to answer ---------------------
start "seppia-suite-server" /min %PY% server.py
set /a TRIES=0
:waitloop
set /a TRIES+=1
curl -s -m 2 http://127.0.0.1:8470/api/state >nul 2>&1
if not errorlevel 1 goto ready
if %TRIES% GEQ 40 goto failed
>nul "%SystemRoot%\System32\ping.exe" -n 2 127.0.0.1
goto waitloop

:ready
echo [ok] backend ready - opening dashboard.
start "" "http://127.0.0.1:8470/"
popd & exit /b 0

:failed
echo.
echo [ERROR] backend did not start after 40 s.
echo         Check logs\suite.log, and try running this in a console to see the error:
echo             %PY% server.py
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
set "PY=%1"
exit /b 0
