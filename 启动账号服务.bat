@echo off
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
if not exist "%PY%" (
  where python >nul 2>nul
  if errorlevel 1 (
    echo 未找到 Python 3.10，请先安装 Python 3.10 并勾选 Add Python to PATH
    pause
    exit /b 1
  )
  set "PY=python"
)
"%PY%" im.py --server --host 0.0.0.0 --port 9001
pause
