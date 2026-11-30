@echo off
setlocal
title ELF3 Voice Console 1.0 - Launcher
cd /d "%~dp0"
call "%~dp0python-path.bat"
if errorlevel 1 (
  echo [ERROR] Run the one-click installer in the package root first.
  pause
  exit /b 1
)
rem launcher.py checks the product and version before reusing an open page.
start "" "%ELF3_PYW%" "%~dp0launcher.py"
exit /b 0
