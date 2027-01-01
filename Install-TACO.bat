@echo off
rem TACO installer launcher. Runs install.ps1 (in the folder next to this file) for this window only.
cd /d "%~dp0"
for /d %%D in (*) do if exist "%%D\install.ps1" set "TACO_PS=%%D\install.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -File "%TACO_PS%" -Lang en %*
