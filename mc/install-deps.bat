@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Installing MC automation dependency (playwright-core) ===
where node >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Node.js not found. Please install Node.js from https://nodejs.org/ and re-run.
  pause
  exit /b 1
)
call npm install --no-audit --no-fund
if errorlevel 1 (
  echo [ERROR] npm install failed. Check network / npm registry, or ask admin for node_modules.zip
  echo          and extract it into this mc\node_modules folder.
  pause
  exit /b 1
)
echo [OK] playwright-core installed. Click the refresh button on the tool page to retry.
pause
