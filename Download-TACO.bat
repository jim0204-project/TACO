@echo off
rem Downloads the latest TACO from GitHub and installs it. This single file is all you need.
set "F=%TEMP%\get-taco.ps1"
echo Downloading TACO installer...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/jim0204-project/TACO/main/get-taco.ps1' -OutFile $env:F -ErrorAction Stop } catch { Write-Host $_.Exception.Message; exit 1 }"
if errorlevel 1 (echo. & echo Download failed. Check your internet connection and try again. & pause & exit /b 1)
powershell -NoProfile -ExecutionPolicy Bypass -File "%F%" -Lang en %*
