@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw pikpak_overlay.py
    exit /b
)
where py >nul 2>nul
if %errorlevel%==0 (
    start "" py -3 pikpak_overlay.py
    exit /b
)
where python >nul 2>nul
if %errorlevel%==0 (
    start "" python pikpak_overlay.py
    exit /b
)
echo Python 3 not found. Install Python 3.10+ (check "Add Python to PATH").
pause
