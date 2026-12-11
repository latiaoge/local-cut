@echo off
chcp 65001 >nul
cd /d "%~dp0"
title video-use

rem ASCII only on purpose -- same rule as deploy\deploy.bat.
rem cmd parses a batch file with the code page active *line by line*; a UTF-8
rem file with Chinese remarks plus "chcp 65001" makes cmd re-read byte offsets
rem and swallow the remark into the next command, which is how you get
rem   '?server.py...' is not recognized
rem plus "can't open file C:\Windows\system32\server.py" from the wrong directory.
rem
rem Extra args go straight to server.py:
rem   start.bat --host 127.0.0.1
rem   start.bat --port 9000 --no-open
rem
rem The loop is for "restart" clicked in the web UI: server.py then exits with
rem 100 and we simply run it again in this very window. Without the loop the
rem window would close together with the old process, and cmd sends a close
rem event to everything attached to it -- the fresh process would die too.
set VU_RESTART_LOOP=1
:again
py -3.11 -c "import sys" >nul 2>nul
if errorlevel 1 goto plain_python
py -3.11 -u server.py %*
goto served
:plain_python
python -u server.py %*
:served
if errorlevel 100 goto again
if errorlevel 1 pause
