@echo off
rem ---------------------------------------------------------------------------
rem  Shared preamble for the run_*.bat wrappers -- not meant to be run directly.
rem
rem  Locates a Python interpreter and checks the emulator's prerequisites.
rem  On success sets PY. On failure prints the reason and sets SETUP_ERR=1.
rem
rem  Deliberately has no "setlocal": the caller needs the variables back.
rem  Call it as:   call "%~dp0_setup.bat"
rem ---------------------------------------------------------------------------
set "PY="
set "SETUP_ERR="

where python >nul 2>&1
if not errorlevel 1 set "PY=python"
if defined PY goto :haspy
where py >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if defined PY goto :haspy
if exist "C:\Python314\python.exe" set "PY=C:\Python314\python.exe"
:haspy

if not defined PY (
    echo [ERROR] No Python interpreter found on PATH.
    echo         Install Python 3, or edit _setup.bat to point at python.exe.
    set "SETUP_ERR=1"
    goto :eof
)

rem Any *.bin here is treated as a flash image (selftest.bat boots them all;
rem the run_* demos use the default one unless -img says otherwise).
if not exist "*.bin" (
    echo [ERROR] No firmware image ^(*.bin^) found in "%CD%".
    echo         The default demos expect Manta_DVBT2_DVBT018.bin.
    set "SETUP_ERR=1"
    goto :eof
)

%PY% -c "import unicorn, capstone" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Missing Python packages. Install them with:
    echo         %PY% -m pip install unicorn capstone
    set "SETUP_ERR=1"
    goto :eof
)

goto :eof
