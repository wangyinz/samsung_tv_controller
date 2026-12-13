@echo off
setlocal
set "RUNTIME=%LOCALAPPDATA%\QN990FController\venv\Scripts\python.exe"
if not exist "%RUNTIME%" (
    echo Install Samsung TV Controller first.
    pause
    exit /b 1
)
"%RUNTIME%" -E -s -B "%~dp0ip_remote_cli.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
