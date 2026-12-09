@echo off
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    set PY=py -3
) else (
    set PY=python
)
%PY% -m pip install --upgrade pyinstaller
%PY% -m PyInstaller --noconfirm --clean --onefile --noconsole --name PikPakOverlay pikpak_overlay.py
if exist "dist\PikPakOverlay.exe" (
    echo.
    echo Build OK: dist\PikPakOverlay.exe
) else (
    echo.
    echo Build FAILED. See the messages above.
)
pause
