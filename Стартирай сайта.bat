@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title Olympiad Prep Terminal - Server
set "URL=http://localhost:8000/index.html"

rem If the site is already running, just open it.
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/index.html' -UseBasicParsing -TimeoutSec 1; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; exit 1"
if not errorlevel 1 (
    start "" "%URL%"
    exit /b 0
)

rem Start the Flask server (site + API + dashboard) in its own window.
start "Olympiad Prep Terminal - Server" cmd /k "cd /d "%~dp0" && call "%~dp0pipeline\py.bat" pipeline\serve.py"

rem Wait until the server responds (max ~15 seconds).
powershell -NoProfile -Command "for ($i=0; $i -lt 50; $i++) { try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/index.html' -UseBasicParsing -TimeoutSec 1; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; Start-Sleep -Milliseconds 300 }; exit 1"
if errorlevel 1 (
    echo The server did not start. Check the "Olympiad Prep Terminal - Server" window.
    pause
    exit /b 1
)

start "" "%URL%"
exit /b 0
