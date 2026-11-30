@echo off
rem ---------------------------------------------------------------
rem  Resolve the Python interpreter for this installation.
rem  Pure ASCII + CRLF. No setlocal: the caller needs these vars.
rem
rem  v7.0: order is
rem    1. ..\runtime\python.txt / pythonw.txt  (written by the
rem       one-click installer; points at the private venv)
rem    2. conda env robot_dev in the usual Anaconda locations
rem    3. python.exe / pythonw.exe on PATH
rem  Do not hard-code a single drive letter here: the whole folder
rem  is meant to be copied to another computer as-is.
rem ---------------------------------------------------------------
set "ELF3_PY="
set "ELF3_PYW="
set "ELF3_RUNTIME=%~dp0..\runtime"

if exist "%ELF3_RUNTIME%\python.txt" set /p ELF3_PY=<"%ELF3_RUNTIME%\python.txt"
if exist "%ELF3_RUNTIME%\pythonw.txt" set /p ELF3_PYW=<"%ELF3_RUNTIME%\pythonw.txt"

if not defined ELF3_PY if exist "D:\anaconda3\envs\robot_dev\python.exe" set "ELF3_PY=D:\anaconda3\envs\robot_dev\python.exe"
if not defined ELF3_PYW if exist "D:\anaconda3\envs\robot_dev\pythonw.exe" set "ELF3_PYW=D:\anaconda3\envs\robot_dev\pythonw.exe"
if not defined ELF3_PY if exist "%USERPROFILE%\anaconda3\envs\robot_dev\python.exe" set "ELF3_PY=%USERPROFILE%\anaconda3\envs\robot_dev\python.exe"
if not defined ELF3_PYW if exist "%USERPROFILE%\anaconda3\envs\robot_dev\pythonw.exe" set "ELF3_PYW=%USERPROFILE%\anaconda3\envs\robot_dev\pythonw.exe"
if not defined ELF3_PY if exist "C:\ProgramData\anaconda3\envs\robot_dev\python.exe" set "ELF3_PY=C:\ProgramData\anaconda3\envs\robot_dev\python.exe"
if not defined ELF3_PYW if exist "C:\ProgramData\anaconda3\envs\robot_dev\pythonw.exe" set "ELF3_PYW=C:\ProgramData\anaconda3\envs\robot_dev\pythonw.exe"
if not defined ELF3_PY if exist "D:\anaconda3\python.exe" set "ELF3_PY=D:\anaconda3\python.exe"
if not defined ELF3_PYW if exist "D:\anaconda3\pythonw.exe" set "ELF3_PYW=D:\anaconda3\pythonw.exe"

if not defined ELF3_PY for %%I in (python.exe) do if not "%%~$PATH:I"=="" set "ELF3_PY=%%~$PATH:I"
if not defined ELF3_PYW for %%I in (pythonw.exe) do if not "%%~$PATH:I"=="" set "ELF3_PYW=%%~$PATH:I"

exit /b 0
