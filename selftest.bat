@echo off
setlocal
rem ---------------------------------------------------------------------------
rem  MODE: SELF-TEST -- boot every flash image and check the UART output.
rem
rem  Runs the emulator the way run_normal.bat does (no key pressed) for each
rem  *.bin in this folder, then requires a list of known-good strings in the
rem  captured log. Missing string = failure, and the exit code is 1, so this
rem  can be used as a regression check after changing the emulator.
rem
rem  Expected strings live in selftest.py, or in a <image-stem>.expect file
rem  dropped next to a .bin -- that way a new flash dump needs no code edit.
rem
rem  Writes selftest_<image>_<scenario>.log per run.
rem
rem  Usage:  selftest.bat                      every *.bin, normal boot
rem          selftest.bat 120                  shorter budget per run
rem          selftest.bat --hitkey             also do the Enter-at-autoboot run
rem          selftest.bat --img other.bin      just that image
rem          selftest.bat --list               show the plan, run nothing
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
call "%~dp0_setup.bat"
if defined SETUP_ERR exit /b 1

echo === MODE: SELF-TEST -- boot each image, require known strings ===
echo Each image takes a couple of minutes; the boot log scrolls by as it runs.
echo.
%PY% -u "selftest.py" %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (echo SELF-TEST RESULT: PASS) else (echo SELF-TEST RESULT: FAIL ^(exit %RC%^))

rem Keep the window open when the file was double-clicked in Explorer, but not
rem when it was started from a console that will stay open anyway.
echo %cmdcmdline% | find /i "%~nx0" >nul
if not errorlevel 1 pause

exit /b %RC%
