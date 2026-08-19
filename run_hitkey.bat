@echo off
setlocal
rem ---------------------------------------------------------------------------
rem  MODE: HIT-KEY -- interrupt autoboot and land on the U-Boot command prompt.
rem
rem  Presses Enter at the "Hit any key to stop autoboot" prompt, then types a
rem  command (printenv by default). Reaches the "k5ap#" shell.
rem
rem  The firmware is completely unmodified. The one thing that matters is the
rem  key: it must be Enter (0x0D). MStar's abortboot reads and discards space,
rem  ESC, Ctrl-C and ordinary letters without aborting, which is why pressing
rem  "any key" appears to do nothing. bootdelay=0 does not block this -- U-Boot
rem  still runs a zero-delay key check.
rem
rem  Writes uart_hitkey.log.
rem
rem  Usage:  run_hitkey.bat                    press Enter, run printenv
rem          run_hitkey.bat --cmd version      run a different command
rem          run_hitkey.bat 60                 shorter run
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
call "%~dp0_setup.bat"
if defined SETUP_ERR exit /b 1

echo === MODE: HIT-KEY -- Enter at the autoboot prompt, then a command ===
echo This takes a couple of minutes; the boot log scrolls by as it runs.
echo.
%PY% -u "run_hitkey.py" %*
set "RC=%ERRORLEVEL%"

rem Keep the window open when the file was double-clicked in Explorer, but not
rem when it was started from a console that will stay open anyway.
echo %cmdcmdline% | find /i "%~nx0" >nul
if not errorlevel 1 pause

exit /b %RC%
