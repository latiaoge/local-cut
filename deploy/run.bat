@echo off
rem Drag a video file onto this bat, or: run.bat "D:\path\video.mp4"
chcp 65001 >nul 2>&1
if "%~1"=="" (
  echo Usage: drag a video file onto this bat, or
  echo        run.bat "D:\path\video.mp4"
  echo.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" -Video "%~1"
if errorlevel 1 pause
