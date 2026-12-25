@echo off
rem Stop jenkins-tool server (Windows). Double-click me.
rem NOTE: keep this file ASCII-only, or cmd will garble it (GBK vs UTF-8).
rem Port 8766 (8765 is taken by a java.exe on this machine).
cd /d "%~dp0"
set PORT=8766

set BUSY=
set KILLED=
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%PORT%" ^| findstr "LISTENING"') do (
  set BUSY=1
  rem Only kill it if the listener is really python (don't kill other apps).
  tasklist /fi "PID eq %%p" 2>nul | find /i "python" >nul && (
    taskkill /f /pid %%p >nul 2>nul
    set KILLED=1
  )
)
if defined BUSY (
  if defined KILLED (
    echo Server stopped. Double-click start-windows.bat to start it again.
  ) else (
    echo Port %PORT% is used by another program, not jenkins-tool. Nothing stopped.
    echo Find it: netstat -ano ^| findstr ":%PORT%"
  )
) else (
  echo Server was not running.
)
