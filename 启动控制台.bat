@echo off
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist "%~dp0.runtime" mkdir "%~dp0.runtime"
set TEMP=%~dp0.runtime
set TMP=%~dp0.runtime
set SSLKEYLOGFILE=%~dp0.runtime\sslkey.log
python web_app.py
pause
