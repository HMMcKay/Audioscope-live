@echo off
REM ===========================================================================
REM  audioscope-live  ::  build a standalone Windows .exe with PyInstaller
REM
REM  Produces  dist\audioscope-live.exe  -- a single self-contained binary
REM  (PortAudio + numpy + rich bundled) that needs no Python install to run.
REM ===========================================================================
setlocal

cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo [build] Python 3 not found on PATH. Install it and retry.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [build] Creating build virtual environment ...
    %PY% -m venv .venv
)

set "VENV_PY=.venv\Scripts\python.exe"
echo [build] Installing dependencies + PyInstaller ...
"%VENV_PY%" -m pip install --upgrade pip >nul
"%VENV_PY%" -m pip install -r requirements.txt pyinstaller
if errorlevel 1 (
    echo [build] Install failed.
    pause
    exit /b 1
)

echo [build] Running PyInstaller ...
"%VENV_PY%" -m PyInstaller ^
    --onefile ^
    --console ^
    --name audioscope-live ^
    --collect-all sounddevice ^
    audioscope_live.py
if errorlevel 1 (
    echo [build] PyInstaller failed.
    pause
    exit /b 1
)

echo.
echo [build] Done.  ->  dist\audioscope-live.exe
endlocal
