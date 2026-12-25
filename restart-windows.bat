@echo off
rem Restart jenkins-tool server (Windows). Double-click me.
rem NOTE: keep this file ASCII-only, or cmd will garble it (GBK vs UTF-8).
rem Restarting does NOT lose history; running tasks resume tracking.
rem Port 8766 (8765 is taken by a java.exe on this machine).
cd /d "%~dp0"
set PORT=8766

echo Stopping old server ...
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%PORT%" ^| findstr "LISTENING"') do (
  tasklist /fi "PID eq %%p" 2>nul | find /i "python" >nul && taskkill /f /pid %%p >nul 2>nul
)
timeout /t 2 /nobreak >nul

call "%~dp0start-windows.bat"
