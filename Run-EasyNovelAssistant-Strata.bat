@echo off
chcp 65001 > NUL
setlocal

set "ROOT=%~dp0"
set "KOBOLD_URL=http://127.0.0.1:5001/api/v1/model"

echo [1/2] Checking Strata bridge endpoint: %KOBOLD_URL%
C:\Windows\System32\curl.exe -sS "%KOBOLD_URL%" > NUL
if errorlevel 1 (
  echo [INFO] Strata bridge is not on 127.0.0.1:5001 yet.
  echo         Run EasyNovelAssistant and pick "Strata" in the settings menu;
  echo         it starts the bridge and the Strata server automatically.
  echo         (Or run: python EasyNovelAssistant\src\strata_backend.py --listen-port 5001 --upstream http://127.0.0.1:8095^)
)

echo [2/2] Launching EasyNovelAssistant
call "%ROOT%Run-EasyNovelAssistant.bat"
exit /b %errorlevel%
