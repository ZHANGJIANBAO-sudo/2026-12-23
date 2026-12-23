@echo off
cd /d "%~dp0"
"C:\Users\zhang\AppData\Local\Programs\Python\Python310\python.exe" peer.py --server --host 0.0.0.0 --port 9000
pause
