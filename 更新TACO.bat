@echo off
rem Update TACO: pull the latest code from GitHub, then install any new Python packages.
cd /d "%~dp0"
git pull
if errorlevel 1 (echo. & echo git pull failed. Check the message above. & pause & exit /b 1)
".venv\Scripts\python.exe" -m pip install -r requirements.txt
echo.
echo Done. Quit TACO from the system tray and start it again.
pause
