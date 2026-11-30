@echo off
rem Return both interpreter paths in the caller's environment.
chcp 65001 >nul
set "ELF3_PY="
set "ELF3_PYW="
set "ELF3_VENV="
if not exist "%~dp0..\runtime\venv-path.txt" exit /b 1
set /p "ELF3_VENV="<"%~dp0..\runtime\venv-path.txt"
if not defined ELF3_VENV exit /b 1

pushd "%~dp0.." || exit /b 1
for %%D in ("%ELF3_VENV%") do (
  if exist "%%~fD\Scripts\python.exe" set "ELF3_PY=%%~fD\Scripts\python.exe"
  if exist "%%~fD\Scripts\pythonw.exe" set "ELF3_PYW=%%~fD\Scripts\pythonw.exe"
)
popd
set "ELF3_VENV="
if not defined ELF3_PY exit /b 1
if not defined ELF3_PYW set "ELF3_PYW=%ELF3_PY%"
exit /b 0
