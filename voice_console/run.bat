@echo off
chcp 65001 >nul
title ELF3 Voice Console 1.0
cd /d "%~dp0"
call "%~dp0python-path.bat"
if not defined ELF3_PY (
  echo [ERROR] Python not found.
  echo Run the one-click installer in the package root first.
  pause
  exit /b 1
)
"%ELF3_PY%" app.py
pause
exit /b 0
