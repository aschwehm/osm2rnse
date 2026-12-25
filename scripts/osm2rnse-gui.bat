@echo off
rem Double-click launcher for the osm2rnse browser GUI (needs Python 3.11+).
setlocal
title osm2rnse-gui
set "ROOT=%~dp0.."
set "PYTHONPATH=%ROOT%\src"
set "VENVPY=%ROOT%\.venv\Scripts\python.exe"
set "CHECK=import sys; sys.exit(sys.version_info < (3, 11))"

"%VENVPY%" -c "%CHECK%" >nul 2>&1
if not errorlevel 1 goto run_venv
py -3 -c "%CHECK%" >nul 2>&1
if not errorlevel 1 goto run_py
python -c "%CHECK%" >nul 2>&1
if not errorlevel 1 goto run_python

echo.
echo   Python 3.11 or newer was not found.
echo   Install it from https://www.python.org/downloads/
echo   and tick "Add python.exe to PATH" during setup.
echo.
pause
exit /b 1

:run_venv
"%VENVPY%" -m osm2rnse.gui %*
goto done
:run_py
py -3 -m osm2rnse.gui %*
goto done
:run_python
python -m osm2rnse.gui %*

:done
if not errorlevel 1 exit /b 0
echo.
echo   osm2rnse-gui stopped with an error, see the messages above.
echo   If port 8765 is busy, run: osm2rnse-gui.bat --port 8766
pause
exit /b 1
