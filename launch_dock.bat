@echo off
REM ===================================================================
REM  Launch the xsphere camera dock (standalone: cameras, live view,
REM  recording, timelapse) in your browser at http://localhost:PORT/
REM
REM  Double-click it, or run it with the cameras to open, e.g.
REM      launch_dock.bat zelux
REM      launch_dock.bat zelux:12345 sim
REM  Camera tokens: zelux, zelux:SERIAL, ids, ids:SERIAL, sim (no hardware).
REM  With several Zeluxes attached, name the serial: a bare "zelux" is refused
REM  rather than binding an arbitrary one. `python -m camera_dock.check` lists
REM  the serials it finds and anything missing on this machine.
REM
REM  Recordings go to recordings\ in this folder. Ctrl+C here stops the dock.
REM ===================================================================
title xsphere camera dock
cd /d "%~dp0"

set "CAMERAS=zelux"
if not "%~1"=="" set "CAMERAS=%*"
set "PORT=8000"

REM --- find a Python with the dock's dependencies ---
REM  A .venv in this folder first, then a conda base, then python on PATH.
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY if exist "%USERPROFILE%\anaconda3\python.exe" set "PY=%USERPROFILE%\anaconda3\python.exe"
if not defined PY if exist "%USERPROFILE%\miniconda3\python.exe" set "PY=%USERPROFILE%\miniconda3\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\anaconda3\python.exe" set "PY=%LOCALAPPDATA%\anaconda3\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\miniconda3\python.exe" set "PY=%LOCALAPPDATA%\miniconda3\python.exe"
if not defined PY where python >nul 2>&1 && set "PY=python"
if not defined PY (
  echo Could not find Python. See README.md, "Install on a new machine".
  pause
  exit /b 1
)

REM --- one dock per machine: the cameras can only be open in one program ---
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 1 } else { exit 0 }"
if errorlevel 1 (
  echo Port %PORT% is already in use: the dock ^(or the DAQ panel^) looks like it is running.
  echo Opening it instead.
  start "" "http://localhost:%PORT%/"
  pause
  exit /b 1
)

echo Launching camera dock: %CAMERAS%
echo   python : %PY%
echo   open   : http://localhost:%PORT%/    ^(Ctrl+C in this window to stop^)
echo.

REM --- open the page once the dock answers (not a fixed sleep) ---
start "" powershell -NoProfile -WindowStyle Hidden -Command "for ($i=0; $i -lt 60; $i++) { try { if ((Invoke-WebRequest -UseBasicParsing -Uri 'http://localhost:%PORT%/' -TimeoutSec 2).StatusCode -eq 200) { Start-Process 'http://localhost:%PORT%/'; break } } catch { Start-Sleep -Milliseconds 500 } }"

"%PY%" -m camera_dock.webapp %CAMERAS% --host 0.0.0.0 --port %PORT%

echo.
echo Camera dock stopped. Press any key to close this window.
pause >nul
