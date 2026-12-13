@echo off
setlocal
set "RUNTIME=%LOCALAPPDATA%\QN990FController\venv\Scripts\python.exe"
if not exist "%RUNTIME%" (
    echo No installed controller. Launching the manual console with its own pairing.
    py -3 -E -s -B "%~dp0ip_remote_cli.py" --standalone %*
    goto done
)
"%RUNTIME%" -E -s -B "%~dp0ip_remote_cli.py" %*
:done
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
