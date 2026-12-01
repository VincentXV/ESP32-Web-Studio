@echo off
cd /d "%~dp0"
echo Starting ESP32 Studio...
for /f "usebackq tokens=2,*" %%A in (`reg query HKCU\Environment /v Path 2^>nul`) do set "PATH=%%B;%PATH%"
uv run --python 3.15 python server.py
pause
