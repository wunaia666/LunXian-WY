@echo off
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "LEDGER_DATA_DIR="
".venv\Scripts\python.exe" manage.py reset_admin_password --browser
if errorlevel 1 pause
