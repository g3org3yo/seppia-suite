@echo off
setlocal
title Seppia Suite - setup
pushd "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
echo.
if "%~1"=="" pause
popd
