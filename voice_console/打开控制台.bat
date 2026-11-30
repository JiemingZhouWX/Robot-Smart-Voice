@echo off
rem ---------------------------------------------------------------
rem  Voice Console - single entry point (launcher)
rem  Starts launcher.py with pythonw (no console window), then the
rem  launcher itself opens http://127.0.0.1:8771/ in the browser.
rem
rem  v7.6: double-clicking no longer auto-starts the console. It only
rem  brings up the launcher page; you press Start there when ready.
rem  (v6.5 - v7.5 POSTed /api/launch from here, so the button flipped
rem  to "stop and exit" a second after the page opened.)
rem
rem  NOTE: keep this file pure ASCII + CRLF. cmd.exe mis-parses
rem  UTF-8 batch files whose codepage changes mid-file, which shows
rem  up as "'xxx' is not recognized" and the window closes at once.
rem  Chinese prompts were removed on purpose (see run.bat header).
rem ---------------------------------------------------------------
setlocal
title Voice Console Launcher
cd /d "%~dp0"

rem v7.0: interpreter comes from python-path.bat (installer-written runtime
rem first, then a local Anaconda robot_dev, then PATH). No drive letters here.
call "%~dp0python-path.bat"
if not defined ELF3_PYW set "ELF3_PYW=%ELF3_PY%"
if not defined ELF3_PYW (
  echo [ERROR] Python not found. Run the one-click installer in the package root.
  pause
  exit /b 1
)

rem Already running? Just show the page again instead of spawning a second one.
rem --noproxy: a system-wide http_proxy would otherwise eat loopback calls.
curl -s --noproxy "*" -o nul http://127.0.0.1:8771/
if not errorlevel 1 (
  start "" http://127.0.0.1:8771/
  exit /b 0
)

start "" "%ELF3_PYW%" "%~dp0launcher.py"
exit /b 0
