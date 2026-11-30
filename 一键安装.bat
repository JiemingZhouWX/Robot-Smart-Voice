@echo off
rem ---------------------------------------------------------------
rem  ELF3 Voice Console - one-click setup
rem
rem  Double-click after copying this folder to a new computer.
rem  This file only finds *a* Python to run installer\install.py;
rem  install.py itself picks CPython 3.11, builds the private venv
rem  under runtime\pyenv and installs the bundled wheels offline.
rem
rem  NOTE: keep this file pure ASCII + CRLF. cmd.exe mis-parses
rem  UTF-8 batch files whose codepage changes mid-file.
rem ---------------------------------------------------------------
chcp 65001 >nul
setlocal EnableExtensions EnableDelayedExpansion
rem Force UTF-8 inside every python child: pip reads -r files with the
rem system locale otherwise, and GBK cannot decode the UTF-8 lock file.
set "PYTHONUTF8=1"
title ELF3 Voice Console - Setup
cd /d "%~dp0"

echo ==============================================================
echo  ELF3 Voice Console  ^|  one-click setup
echo  folder: %CD%
echo ==============================================================

rem Anything able to run install.py is enough; the 3.11 choice happens later.
set "PY="
if exist "runtime\pyenv\Scripts\python.exe" set "PY=%CD%\runtime\pyenv\Scripts\python.exe"
if not defined PY if exist "runtime\conda311\python.exe" set "PY=%CD%\runtime\conda311\python.exe"
if not defined PY if exist "runtime\miniconda3\python.exe" set "PY=%CD%\runtime\miniconda3\python.exe"
if not defined PY for %%R in (
  "D:\anaconda3"
  "%USERPROFILE%\anaconda3"
  "%LOCALAPPDATA%\anaconda3"
  "C:\ProgramData\anaconda3"
  "%USERPROFILE%\miniconda3"
  "%LOCALAPPDATA%\miniconda3"
  "D:\miniconda3"
) do (
  if not defined PY if exist "%%~R\envs\robot_dev\python.exe" set "PY=%%~R\envs\robot_dev\python.exe"
  if not defined PY if exist "%%~R\python.exe" set "PY=%%~R\python.exe"
)
if not defined PY for %%I in (python.exe) do if not "%%~$PATH:I"=="" set "PY=%%~$PATH:I"

if not defined PY call :bootstrap_miniconda
if not defined PY (
  echo.
  echo [ERROR] No Python found and the bundled Miniconda did not install.
  echo         Options:
  echo           1^) install Anaconda, then run this file again
  echo           2^) put Miniconda3-py311_*.exe into installer\miniconda\
  echo         If this folder path contains spaces or non-ASCII characters,
  echo         move it to something like D:\elf3-voice and run again.
  pause
  exit /b 1
)

echo.
echo [setup] bootstrap interpreter: !PY!
echo.
"!PY!" "installer\install.py"
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
  echo [ERROR] setup exited with code %RC%. Read the messages above.
) else (
  echo [done] You can close this window.
)
pause
exit /b %RC%

:bootstrap_miniconda
rem Only reached when this machine has no Python at all. Installs into the
rem package folder, so nothing outside it is touched: no registry entry,
rem no PATH change, no Python registered as a file association.
rem Miniconda's /D= rejects spaces and non-ASCII (even %%~sI short paths
rem with '~'), so a spacey folder path will fail here on purpose.
set "MC="
for %%F in ("installer\miniconda\Miniconda3-*.exe") do set "MC=%%~fF"
if not defined MC exit /b 0
echo.
echo [bootstrap] Installing bundled Miniconda, no registry / no PATH changes
echo             target: %CD%\runtime\miniconda3
"!MC!" /InstallationType=JustMe /RegisterPython=0 /AddToPath=0 /NoRegistry=1 /S /D=%CD%\runtime\miniconda3
if exist "runtime\miniconda3\python.exe" set "PY=%CD%\runtime\miniconda3\python.exe"
exit /b 0
