@echo off
cd /d "%~dp0"
set "PYW=%LOCALAPPDATA%\Programs\Python\Python310\pythonw.exe"
if not exist "%PYW%" (
  where pythonw >nul 2>nul
  if errorlevel 1 (
    echo 未找到 Python 3.10 的 pythonw.exe，请先安装 Python 3.10 并勾选 Add Python to PATH
    pause
    exit /b 1
  )
  set "PYW=pythonw"
)
start "" "%PYW%" "recorder.py"
