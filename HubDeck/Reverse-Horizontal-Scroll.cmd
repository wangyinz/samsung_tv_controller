@echo off
setlocal
set "PYTHON=%LOCALAPPDATA%\QN990FController\venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Install Samsung TV Controller first, then start HubDeck.
    pause
    exit /b 1
)
"%PYTHON%" -B "%~dp0reverse_horizontal_scroll.py" %*
set "SCROLL_RESULT=%ERRORLEVEL%"
pause
exit /b %SCROLL_RESULT%
