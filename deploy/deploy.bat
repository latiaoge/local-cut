@echo off
rem Double-click entry for deploy.ps1. ASCII only on purpose: cmd's codepage
rem handling mangles non-ASCII batch files.
chcp 65001 >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy.ps1" %*
set RC=%ERRORLEVEL%
echo.
pause
exit /b %RC%
