@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
if not exist "%PY%" (
  where python >nul 2>nul
  if errorlevel 1 (
    echo Python 3.10 not found. Please install Python 3.10 and check "Add Python to PATH".
    pause
    exit /b 1
  )
  set "PY=python"
)
echo Installing dependencies, please wait...
"%PY%" -m pip install --upgrade pip
"%PY%" -m pip install -r requirements.txt
echo.
echo Done. Now run "start_chat.bat" / "启动视频聊天.bat".
pause
