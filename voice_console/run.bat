@echo off
rem ---------------------------------------------------------------
rem  Voice console - service launcher
rem  NOTE: keep this file pure ASCII + CRLF. cmd.exe mis-parses
rem  UTF-8 batch files whose codepage changes mid-file, which shows
rem  up as garbage lines such as "'l' is not recognized".
rem  Normal entry point is the browser launcher bat in this folder.
rem
rem  v7.0: the interpreter is resolved by python-path.bat, so this
rem  folder can be copied to another computer (different drive,
rem  different Anaconda location) without editing anything here.
rem ---------------------------------------------------------------
chcp 65001 >nul
title Voice Console
cd /d "%~dp0"
call "%~dp0python-path.bat"
if not defined ELF3_PY (
  echo [ERROR] Python not found.
  echo Run the one-click installer in the package root first,
  echo or install Anaconda with an environment named robot_dev.
  pause
  exit /b 1
)
"%ELF3_PY%" app.py
pause
exit /b 0
