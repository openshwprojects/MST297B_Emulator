@echo off
setlocal
rem ---------------------------------------------------------------------------
rem  MODE: CONSOLE -- interactive U-Boot shell on the emulated board.
rem
rem  Boots the firmware, presses Enter at the autoboot prompt for you, and then
rem  connects your keyboard to the emulated UART receiver. Once "k5ap#" appears
rem  you are typing at the real bootloader. Full line editing works, verified
rem  against the emulated shell: Backspace erases, Up/Down recall history,
rem  Left/Right/Home/End/Delete move and edit the line.
rem  Try:  printenv, setenv foo bar, spi_rdc 0x80B00000 0x0 0x40
rem
rem  Give it 30-60 seconds to boot to the prompt -- the log scrolls past first.
rem  Press Ctrl-C to end the session.
rem
rem  Scripted (non-interactive) use: redirect stdin and the text is typed for
rem  you, one byte at a time, exactly as if you had entered it:
rem       run_console.bat < demo_commands.txt
rem       echo printenv | run_console.bat
rem
rem  Usage:  run_console.bat            interactive, 1 hour budget
rem          run_console.bat 300        stop after 5 minutes
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
call "%~dp0_setup.bat"
if defined SETUP_ERR exit /b 1

echo === MODE: CONSOLE -- interactive U-Boot shell ===
echo Booting... wait for the "k5ap#" prompt, then type. Ctrl-C to quit.
echo.
%PY% -u "mst297b_emu.py" -console %*
set "RC=%ERRORLEVEL%"

echo %cmdcmdline% | find /i "%~nx0" >nul
if not errorlevel 1 pause

exit /b %RC%
