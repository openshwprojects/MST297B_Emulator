@echo off
setlocal
rem ---------------------------------------------------------------------------
rem  MODE: NORMAL -- let the board autoboot untouched, no console input.
rem
rem  Writes uart_normal.log, which run_hitkey.bat compares against.
rem
rem  Usage:  run_normal.bat          full run (180s budget)
rem          run_normal.bat 60       shorter run, for a quick check
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
call "%~dp0_setup.bat"
if defined SETUP_ERR exit /b 1

echo === MODE: NORMAL -- autoboot left alone, no key pressed ===
echo This takes a couple of minutes; the boot log scrolls by as it runs.
echo.
%PY% -u "run_normal.py" %*
set "RC=%ERRORLEVEL%"

rem Keep the window open when the file was double-clicked in Explorer, but not
rem when it was started from a console that will stay open anyway.
echo %cmdcmdline% | find /i "%~nx0" >nul
if not errorlevel 1 pause

exit /b %RC%
