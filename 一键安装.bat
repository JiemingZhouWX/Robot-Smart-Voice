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
call :check_python "%CD%\runtime\conda-base\python.exe"
call :check_python "%CD%\runtime\pyenv\Scripts\python.exe"
if defined ELF3_PYTHON call :check_python "%ELF3_PYTHON%"
for %%R in (
  "%USERPROFILE%\anaconda3"
  "%LOCALAPPDATA%\anaconda3"
  "%ProgramData%\anaconda3"
  "%USERPROFILE%\miniconda3"
  "%LOCALAPPDATA%\miniconda3"
) do if not defined PY call :check_python "%%~R\python.exe"

if not defined PY for /f "delims=" %%C in ('where conda 2^>nul') do if not defined PY call :check_conda "%%~C"
if not defined PY for %%I in (python.exe) do if not "%%~$PATH:I"=="" call :check_python "%%~$PATH:I"

if not defined PY call :bootstrap_miniconda
if not defined PY (
  if defined MC_RC (
    echo 未能安装 Python 运行环境，Miniconda 退出代码 %MC_RC%。
    if defined MC_LOG echo %LOG_LABEL%"%MC_LOG%"
  )
  echo 没有找到可用的 Python 安装基座：本机 Python 3.10 及以上、Anaconda / Miniconda 均未命中。
  echo 以下三条任选一条后重试：
  echo   1. 把 Miniconda3-py311_*-Windows-x86_64.exe 放进 installer\miniconda 目录
  echo   2. 安装 CPython 3.11 并加入 PATH
  echo   3. 设置环境变量 ELF3_PYTHON 指向本机 Python 3.11 的完整路径
  echo 安装包要放在纯英文、无空格的路径下，例如 D:\elf3-voice。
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

:check_conda
if defined PY exit /b 0
for %%D in ("%~dp1.." "%~dp1..\..") do if not defined PY call :check_python "%%~fD\python.exe"
exit /b 0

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
