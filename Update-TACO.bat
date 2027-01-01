@echo off
rem Update TACO to the latest version from GitHub. Works with or without Git.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0get-taco.ps1" -Update -Lang en & exit /b
