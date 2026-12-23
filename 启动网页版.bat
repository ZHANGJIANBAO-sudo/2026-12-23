@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
if not exist "%PY%" (
  where python >nul 2>nul
  if errorlevel 1 (
    echo 未找到 Python 3.10，请先安装并勾选 Add Python to PATH
    pause
    exit /b 1
  )
  set "PY=python"
)
"%PY%" web_app.py
pause
