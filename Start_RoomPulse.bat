@echo off
setlocal
pushd "%~dp0"
if errorlevel 1 goto folder_error

py -3 -c "import sqlite3, sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 goto use_py
python -c "import sqlite3, sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 goto use_python

echo RoomPulse needs Python 3.9 or newer with sqlite3.
echo Install Python for Windows, reopen this folder, and try again.
set "roompulse_status=1"
goto finish

:use_py
py -3 run.py %*
set "roompulse_status=%errorlevel%"
goto finish

:use_python
python run.py %*
set "roompulse_status=%errorlevel%"
goto finish

:finish
popd
if not "%roompulse_status%"=="0" pause
exit /b %roompulse_status%

:folder_error
echo Could not open the project folder. Extract the ZIP to a writable folder and retry.
pause
exit /b 1
