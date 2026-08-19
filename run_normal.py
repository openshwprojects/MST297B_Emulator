#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Demo 1 of 2 -- baseline: let the board boot untouched.

No console input is simulated, so the firmware autoboots exactly as it would
with nothing attached to the serial port. Produces uart_normal.log, which
run_hitkey.py compares against.

    python run_normal.py
"""
from demo_common import passthrough_args, report, run

# Single-dash flags (-blk, -cpu MODEL, -noflash, -bootdelay N) are forwarded to
# the emulator, so this also covers the diagnostic runs.
log, stop, injected = run(passthrough_args(), "uart_normal.log")
report("NORMAL RUN -- autoboot left alone, no key pressed",
       log, stop, "uart_normal.log", injected)

if b"Hit any key to stop autoboot" in log:
    print("The board offered the autoboot prompt and booted straight through it.")
    print("Run run_hitkey.py to see whether pressing a key there changes anything.")
