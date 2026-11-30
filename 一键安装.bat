@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
rem pip must decode the UTF-8 requirements on Chinese Windows.
set "PYTHONUTF8=1"
set "LOG_LABEL=安装日志："
set "CLOSE_PROMPT=按任意键退出安装程序。"
title ELF3 语音控制台 1.0 安装
cd /d "%~dp0"

set "PY="
set "MC_LOG="
set "MC_RC="
call :check_python "%CD%\runtime\miniconda3\python.exe"
if defined ELF3_PYTHON call :check_python "%ELF3_PYTHON%"
for %%R in (
  "%USERPROFILE%\anaconda3"
  "%LOCALAPPDATA%\anaconda3"
  "%ProgramData%\anaconda3"
  "%USERPROFILE%\miniconda3"
  "%LOCALAPPDATA%\miniconda3"
) do if not defined PY call :check_python "%%~R\python.exe"
if not defined PY for %%I in (python.exe) do if not "%%~$PATH:I"=="" call :check_python "%%~$PATH:I"

if not defined PY call :bootstrap_miniconda
if not defined PY (
  if defined MC_RC (
    echo 未能安装 Python 运行环境（Miniconda 退出代码 %MC_RC%）。
    if defined MC_LOG echo %LOG_LABEL%"%MC_LOG%"
  ) else (
    echo 缺少可用的 Python 环境。请确认 installer\miniconda 中的离线安装包完整，或安装 Python 3.11 后重试。
  )
  echo %CLOSE_PROMPT%
  pause >nul
  exit /b 1
)

"%PY%" "installer\install.py"
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
  echo 安装程序退出代码：%RC%
)
echo %CLOSE_PROMPT%
pause >nul
exit /b %RC%

:check_python
if defined PY exit /b 0
if not exist "%~1" exit /b 0
"%~1" -c "import sys; sys.exit(sys.version_info[:2] < (3, 10))" >nul 2>nul
if not errorlevel 1 set "PY=%~1"
exit /b 0

:bootstrap_miniconda
set "MC="
for %%F in ("installer\miniconda\Miniconda3-*.exe") do if exist "%%~fF" set "MC=%%~fF"
if not defined MC exit /b 0
set "MC_LOG=%TEMP%\elf3-miniconda-%RANDOM%-%RANDOM%.log"
echo 正在安装随包提供的 Python 运行环境，请稍候。
>"%MC_LOG%" 2>&1 "%MC%" /InstallationType=JustMe /RegisterPython=0 /AddToPath=0 /NoRegistry=1 /NoShortcuts=1 /S /D=%CD%\runtime\miniconda3
set "MC_RC=%ERRORLEVEL%"
if exist "runtime\miniconda3\python.exe" set "PY=%CD%\runtime\miniconda3\python.exe"
if defined PY del /q "%MC_LOG%" >nul 2>&1
if not defined PY if exist "%MC_LOG%" for %%L in ("%MC_LOG%") do if %%~zL equ 0 (
  del /q "%MC_LOG%" >nul 2>&1
  set "MC_LOG="
)
exit /b 0
