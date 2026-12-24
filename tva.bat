@echo off
rem 用法: tva "影片網址或檔案路徑" [其他參數]
chcp 65001 >nul
"%~dp0.venv\Scripts\python.exe" "%~dp0tva.py" %*
