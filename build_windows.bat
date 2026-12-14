@echo off
rem Build RVCLink.exe on Windows. Double-click or run from a terminal.
rem Requires Python 3.12 (or 3.10+) from python.org, with tkinter.
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    set "PY=py -3"
) else (
    set "PY=python"
)

echo Installing client + build dependencies...
%PY% -m pip install --upgrade -r requirements-client.txt
if errorlevel 1 goto :fail

echo Building RVCLink.exe with PyInstaller...
%PY% packaging\build_exe.py --skip-install
if errorlevel 1 goto :fail

echo.
echo Done: dist\RVCLink\RVCLink.exe
echo Distributable zip: dist\RVCLink-win64.zip
pause
exit /b 0

:fail
echo.
echo Build failed. Check the output above.
pause
exit /b 1
