@echo off
REM ===========================================================================
REM  audioscope-live  ::  one-click Windows launcher
REM
REM  Creates an isolated virtual environment on first run, installs the
REM  dependencies, then launches the live monitor. Subsequent runs skip
REM  straight to launch. Any arguments you pass are forwarded to the app,
REM  e.g.  run.bat --list      or   run.bat --window 60 --fps 30
REM ===========================================================================
setlocal

cd /d "%~dp0"

REM --- locate a Python interpreter (prefer the py launcher) -------------------
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo [audioscope] Python 3 was not found on PATH.
    echo             Install it from https://www.python.org/downloads/ ^(check "Add to PATH"^)
    echo             and run this again.
    pause
    exit /b 1
)

REM --- create the venv on first run ------------------------------------------
if not exist ".venv\Scripts\python.exe" (
    echo [audioscope] First run - creating virtual environment in .venv ...
    %PY% -m venv .venv
    if errorlevel 1 (
        echo [audioscope] Failed to create the virtual environment.
        pause
        exit /b 1
    )
    echo [audioscope] Installing dependencies ^(sounddevice, numpy, rich^) ...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [audioscope] Dependency install failed.
        pause
        exit /b 1
    )
)

REM --- launch ----------------------------------------------------------------
".venv\Scripts\python.exe" audioscope_live.py %*
set "RC=%ERRORLEVEL%"

REM keep the window open if launched by double-click and it exited with an error
if not "%RC%"=="0" (
    echo.
    echo [audioscope] exited with code %RC%.
    pause
)
endlocal
exit /b %RC%
