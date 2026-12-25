@echo off
rem Start jenkins-tool server (Windows). Double-click me.
rem NOTE: keep this file ASCII-only, or cmd will garble it (GBK vs UTF-8).
rem Port 8766 (8765 is taken by a java.exe on this machine).
cd /d "%~dp0"
set PORT=8766

rem Already running? Just open the page.
set BUSY=
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%PORT%" ^| findstr "LISTENING"') do set BUSY=1
if defined BUSY (
  rem Port busy: make sure it is really OUR server (python speaking HTTP).
  curl.exe -s -o nul -m 3 http://127.0.0.1:%PORT%/
  if errorlevel 1 (
    echo Port %PORT% is occupied by ANOTHER program, NOT jenkins-tool.
    echo Find it:    netstat -ano ^| findstr ":%PORT%"
    echo Identify:   tasklist /fi "PID eq ^<PID^>"
    echo Then edit PORT in this file and in stop/restart bat files.
    pause
    exit /b 1
  )
  echo Server is already running. Opening: http://127.0.0.1:%PORT%
  echo To restart the server, double-click restart-windows.bat
  start "" http://127.0.0.1:%PORT%
  exit /b 0
)

rem Check python REALLY works (the Microsoft Store alias stub fails here).
python --version >nul 2>nul
if errorlevel 1 (
  echo Python is NOT installed or not working.
  echo Install from: https://www.python.org/downloads/
  echo IMPORTANT: check "Add python.exe to PATH" during setup.
  echo If you ever saw "Python was not found; run without arguments...",
  echo that means Python is still missing - also disable the App Installer
  echo aliases: Settings - Apps - Advanced app settings - App execution aliases.
  pause
  exit /b 1
)

rem Start in background; the bat waits and opens the browser when ready.
rem PYTHONUTF8=1 forces Python UTF-8 mode: default open()/subprocess decoding
rem becomes UTF-8 instead of GBK (Chinese Windows would crash on UTF-8 text).
start "jenkins-tool" /min cmd /c "set PYTHONUTF8=1&& set JENKINS_TOOL_PORT=8766&& set JENKINS_TOOL_NO_BROWSER=1&& python -u jenkins-app.py > .server.log 2>&1"
echo ============ jenkins-tool ============
echo Server is starting in background, waiting for it to come up ...
echo URL: http://127.0.0.1:%PORT%     Log: %~dp0.server.log

set /a TRIES=0
:waitloop
timeout /t 1 /nobreak >nul
curl.exe -s -o nul -m 2 http://127.0.0.1:%PORT%/
if not errorlevel 1 goto up
set /a TRIES+=1
if %TRIES% lss 12 goto waitloop

echo.
echo Server did NOT start. Here is the log (.server.log):
echo ------------------------------------------------
type .server.log 2>nul
echo ------------------------------------------------
echo Send the log above back for diagnosis.
pause
exit /b 1

:up
echo Server is UP. Opening browser ...
start "" http://127.0.0.1:%PORT%
echo You can close this window; the server keeps running.
echo Restart server: double-click restart-windows.bat
echo Stop server:    double-click stop-windows.bat
timeout /t 5 >nul
