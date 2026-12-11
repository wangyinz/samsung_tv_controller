@echo off
setlocal
set "PYTHON=%LOCALAPPDATA%\QN990FController\venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Install Samsung TV Controller first, then start HubDeck.
    pause
    exit /b 1
)
"%PYTHON%" -B "%~dp0configure.py" preview
if errorlevel 1 goto failed
choice /c ARQ /m "Apply listed rotary mappings, Restore originals, or Quit"
if errorlevel 3 exit /b 0
if errorlevel 2 goto restore
"%PYTHON%" -B "%~dp0configure.py" apply
goto done
:restore
"%PYTHON%" -B "%~dp0configure.py" restore
:done
if errorlevel 1 goto failed
pause
exit /b 0
:failed
pause
exit /b 1
