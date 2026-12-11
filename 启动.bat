@echo off
cd /d "%~dp0"
python translator.py
if errorlevel 1 pause
