@echo off
setlocal
cd /d "%~dp0"
"%LOCALAPPDATA%\QN990FController\venv\Scripts\python.exe" -E -s -B plugin.py
