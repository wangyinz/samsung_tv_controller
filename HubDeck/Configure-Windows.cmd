@echo off
setlocal
set "PYTHON=%LOCALAPPDATA%\QN990FController\venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Install Samsung TV Controller first, then start HubDeck.
    pause
    exit /b 1
)
"%PYTHON%" -B "%~dp0native_setup.py" interactive
if errorlevel 1 goto failed
pause
exit /b 0
:failed
pause
exit /b 1
