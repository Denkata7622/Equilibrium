@echo off
chcp 65001 >nul
REM dev.bat — стартира сайта, API и dashboard (pipeline\serve.py)
echo Затваряш този прозорец, за да спреш всичко.

start "Site" cmd /k "cd /d "%~dp0" && call "%~dp0pipeline\py.bat" pipeline\serve.py"

echo.
echo Сайт: http://localhost:8000/
echo Dashboard: http://localhost:8000/dashboard
echo.
pause
