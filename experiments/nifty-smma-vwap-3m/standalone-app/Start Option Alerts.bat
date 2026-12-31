@echo off
rem Starts Option Alerts. The first time it also installs what the app needs.
rem Settings, tokens and the log stay in %LOCALAPPDATA%\OptionAlerts, so a newer copy of this folder keeps them.
setlocal
chcp 65001 >nul
title Option Alerts
rem The zip keeps the app in a folder of its own; on GitHub it is next to this file.
set "APP=%~dp0app"
if not exist "%APP%\app.py" set "APP=%~dp0."
set "DATA=%LOCALAPPDATA%\OptionAlerts"
set "PY=%DATA%\python\Scripts\python.exe"
set "PYTHONUTF8=1"
if not exist "%APP%\app.py" goto notextracted

"%PY%" -c "import flask, waitress, requests, numpy, psutil" >nul 2>nul || goto setup
fc /b "%APP%\requirements.txt" "%DATA%\installed.txt" >nul 2>nul || goto setup
goto run

:setup
echo.
echo  Getting Option Alerts ready. This happens only once and takes a few minutes.
echo  Please keep this window open.
echo.
set "FOUND="
call :look
if defined FOUND goto packages
echo  Option Alerts needs Python, a free program from python.org.
echo  Press any key to install it, or close this window to stop.
pause >nul
echo.
where winget >nul 2>nul || goto byhand
winget install --id Python.Python.3.13 --exact --source winget --scope user --architecture x64
call :look
if not defined FOUND goto byhand

:packages
echo  Installing the parts the app needs...
"%PY%" -m pip install --quiet --disable-pip-version-check --no-input --only-binary :all: -r "%APP%\requirements.txt" || goto nopackages
copy /y "%APP%\requirements.txt" "%DATA%\installed.txt" >nul
echo  Ready.

:run
echo.
echo  Starting. Your browser opens in a few seconds.
"%PY%" "%APP%\app.py" --home "%DATA%" || goto failed
exit /b 0

:look
call :try "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
call :try py -3
call :try python
exit /b 0

:try
if defined FOUND exit /b 0
%* -c "import sys; sys.exit(not ((3, 10) <= sys.version_info[:2] <= (3, 14) and sys.maxsize > 2**32))" >nul 2>nul || exit /b 0
%* -m venv --clear "%DATA%\python" || exit /b 0
set "FOUND=1"
exit /b 0

:notextracted
echo.
echo  The app's files are not next to this one.
echo  Right-click the zip file, choose "Extract All", and start it from the new folder.
goto wait

:byhand
echo.
echo  Python could not be installed automatically. The download page opens now.
echo   1. Under Python 3.13, download "Windows installer (64-bit)" and open it.
echo   2. Tick "Add python.exe to PATH", then click "Install Now".
echo   3. When it is done, start Option Alerts again.
start "" "https://www.python.org/downloads/windows/"
goto wait

:nopackages
echo.
echo  The parts could not be downloaded. Check the internet connection and start again.
goto wait

:failed
echo.
echo  Option Alerts stopped because of a problem. Send a photo of this window to Akshay.

:wait
echo.
echo  Press any key to close this window.
pause >nul
exit /b 1
