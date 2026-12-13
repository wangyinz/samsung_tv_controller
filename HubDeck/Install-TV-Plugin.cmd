@echo off
setlocal
set "PYTHON=%LOCALAPPDATA%\QN990FController\venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Install Samsung TV Controller first.
    pause
    exit /b 1
)
"%PYTHON%" -E -s -B "%~dp0install_plugin.py"
set "result=%ERRORLEVEL%"
pause
exit /b %result%
